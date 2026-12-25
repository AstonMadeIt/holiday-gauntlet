"""DuckLake store for the live cockpit: SQLite catalog, Parquet data, a snapshot per write.

State lives under the gitignored ``state/``. Nothing here writes to ``freeze/``: receipts are copied in from their Git
tags after the same checks that scoring uses.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from src import paths
from src.live_wp import CLOCKS, attribution, pregame_margin
from src.score_v2 import load_results, model_label, read_tagged_freeze

DEFAULT_STATE = paths.ROOT / "state" / "ducklake"
SCHEMA: dict[str, str] = {
    "freeze_receipts": """game_id VARCHAR, sport VARCHAR, model_version VARCHAR, frozen_at_utc TIMESTAMPTZ,
        git_tag VARCHAR, receipt_sha256 VARCHAR, home VARCHAR, away VARCHAR, p_home_ens DOUBLE, p_home_kalshi DOUBLE,
        p_home_dk DOUBLE, mu_margin DOUBLE, sigma_margin DOUBLE, settled_home_win INTEGER, ens_brier DOUBLE,
        mkt_brier DOUBLE""",
    "raw_market_ticks": """game_id VARCHAR, ts_utc TIMESTAMPTZ, venue VARCHAR, yes_bid DOUBLE, yes_ask DOUBLE,
        mid DOUBLE, vig_free_p DOUBLE, spread_cents DOUBLE, volume DOUBLE""",
    "raw_injury_snapshots": """game_id VARCHAR, ts_utc TIMESTAMPTZ, team VARCHAR, player_name VARCHAR, status VARCHAR,
        impact_pts DOUBLE, source VARCHAR""",
    "pregame_qb_reports": """game_id VARCHAR, ts_utc TIMESTAMPTZ, complete BOOLEAN, ruled_out_json VARCHAR""",
    "pit_features_v3": """game_id VARCHAR, as_of_utc TIMESTAMPTZ, sport VARCHAR, srs_diff DOUBLE, ff_diff DOUBLE,
        hca_pts DOUBLE, rest_diff DOUBLE, injury_delta_pts DOUBLE""",
    "submodel_outputs": """game_id VARCHAR, as_of_utc TIMESTAMPTZ, model_id VARCHAR, p_elo DOUBLE, p_ridge DOUBLE,
        p_catboost DOUBLE, p_xgboost DOUBLE, p_ensemble DOUBLE, mu_margin DOUBLE, sigma_margin DOUBLE,
        attribution_json VARCHAR""",
    "live_pbp_wp_trace": """game_id VARCHAR, ts_utc TIMESTAMPTZ, period INTEGER, clock_display VARCHAR,
        sec_remaining DOUBLE, home_score INTEGER, away_score INTEGER, possession VARCHAR, wp_prior DOUBLE,
        wp_live DOUBLE, kalshi_bid DOUBLE, kalshi_ask DOUBLE, kalshi_mid DOUBLE, exec_edge_cents DOUBLE,
        leverage DOUBLE, play_text VARCHAR""",
}
SCHEMA["live_pbp_wp_trace_v2"] = SCHEMA["live_pbp_wp_trace"]  # spread-adjusted model, preserve v1 history
COLUMNS = {t: [c.split()[0] for c in ddl.split(",")] for t, ddl in SCHEMA.items()}


def _q(text: str) -> str:
    return text.replace("'", "''")


def _table(name: str) -> str:
    if name not in SCHEMA:
        raise ValueError(f"unknown table {name!r}")
    return f"lake.{name}"


class LakeStore:
    """One attached DuckLake. Use as a context manager."""

    def __init__(self, state_dir: Path = DEFAULT_STATE) -> None:
        self.state_dir = Path(state_dir).resolve()
        self.data_path = self.state_dir / "parquet"
        self.data_path.mkdir(parents=True, exist_ok=True)
        self.con = duckdb.connect()
        self.con.execute("SET TimeZone = 'UTC'")
        for ext in ("ducklake", "sqlite"):
            self.con.execute(f"INSTALL {ext}")
            self.con.execute(f"LOAD {ext}")
        catalog = self.state_dir / "gauntlet_catalog.sqlite"
        self.con.execute(f"ATTACH 'ducklake:sqlite:{_q(str(catalog))}' AS lake "
                         f"(DATA_PATH '{_q(str(self.data_path))}/')")
        for name, ddl in SCHEMA.items():
            self.con.execute(f"CREATE TABLE IF NOT EXISTS lake.{name} ({ddl})")

    def __enter__(self) -> LakeStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.con.close()

    # --- reads -------------------------------------------------------------------------------------

    def rows(self, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
        cur = self.con.execute(sql, params or [])
        names = [d[0] for d in cur.description or []]
        return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]

    def query_as_of(self, table: str, ts_utc: datetime) -> list[dict[str, Any]]:
        """Rows of ``table`` as the lake stood at ``ts_utc``."""
        if ts_utc.tzinfo is None:
            raise ValueError("ts_utc must carry a timezone")
        stamp = ts_utc.astimezone(UTC).isoformat()
        return self.rows(f"SELECT * FROM {_table(table)} AT (TIMESTAMP => TIMESTAMPTZ '{stamp}')")

    def query_at_version(self, table: str, version: int) -> list[dict[str, Any]]:
        return self.rows(f"SELECT * FROM {_table(table)} AT (VERSION => {int(version)})")

    def snapshots(self) -> list[tuple[int, datetime]]:
        return self.con.execute("SELECT snapshot_id, snapshot_time FROM lake.snapshots() ORDER BY 1").fetchall()

    def versions(self) -> dict[str, str]:
        fmt = self.con.execute("SELECT value FROM ducklake_options('lake') WHERE option_name = 'version'").fetchone()
        ext = self.con.execute(
            "SELECT extension_version FROM duckdb_extensions() WHERE extension_name = 'ducklake'").fetchone()
        return {"duckdb": duckdb.__version__, "ducklake_format": fmt[0] if fmt else "?",
                "ducklake_extension": ext[0] if ext else "?"}

    # --- writes ------------------------------------------------------------------------------------

    def append(self, table: str, rows: Iterable[Mapping[str, Any]]) -> int:
        """Append rows as one snapshot. A missing column is stored as NULL; an unknown one is an error."""
        cols = COLUMNS[table]
        batch = list(rows)
        for r in batch:
            if extra := set(r) - set(cols):
                raise ValueError(f"{table}: unknown columns {sorted(extra)}")
        if batch:
            self.con.execute("BEGIN")
            try:
                self.con.executemany(f"INSERT INTO {_table(table)} VALUES ({', '.join('?' * len(cols))})",
                                     [[r.get(c) for c in cols] for r in batch])
                self.con.execute("COMMIT")
            except Exception:
                self.con.execute("ROLLBACK")
                raise
        return len(batch)

    def flush(self) -> None:
        """Move small inlined writes out of the SQLite catalog into Parquet."""
        self.con.execute("CALL ducklake_flush_inlined_data('lake')")

    def export_parquet(self, table: str, game_id: str, out: Path) -> Path:
        out.parent.mkdir(parents=True, exist_ok=True)
        order = "ts_utc" if "ts_utc" in COLUMNS[table] else "game_id"
        tmp = out.with_suffix(".tmp")
        self.con.execute(f"COPY (SELECT * FROM {_table(table)} WHERE game_id = '{_q(game_id)}' ORDER BY {order}) "
                         f"TO '{_q(str(tmp))}' (FORMAT parquet, COMPRESSION zstd)")
        shutil.move(tmp, out)
        return out

    def backfill_official_receipts(self, root: Path = paths.ROOT) -> dict[str, dict[str, Any]]:
        """Load every tag-verified official freeze and any final score. Safe to repeat.

        Returns the verified freeze documents by game id. A receipt that fails verification raises.
        """
        results = load_results(root / "scores" / "results.csv") if (root / "scores" / "results.csv").exists() else {}
        known = {r["game_id"]: r for r in self.rows("SELECT * FROM lake.freeze_receipts")}
        docs: dict[str, dict[str, Any]] = {}
        fresh: dict[str, list[dict[str, Any]]] = {t: [] for t in SCHEMA}
        for path in sorted((root / "freeze").glob("*.json")):
            if path.name.endswith(".receipt.json"):
                continue
            doc, proof = read_tagged_freeze(root, path.stem)
            gid = doc["game_id"]
            docs[gid] = doc
            if gid not in known:
                for table, row in _receipt_rows(doc, proof):
                    fresh[table].append(row)
        for table, rows in fresh.items():
            self.append(table, rows)
        for gid in docs:
            self._settle(gid, results.get(gid))
        return docs

    def _settle(self, game_id: str, final: Mapping[str, Any] | None) -> None:
        if not final or final["status"] != "FINAL":
            return
        y = int(float(final["home_score"]) > float(final["away_score"]))
        pending = self.con.execute("SELECT 1 FROM lake.freeze_receipts WHERE game_id = ? AND settled_home_win IS NULL",
                                   [game_id]).fetchone()
        if pending:
            self.con.execute(
                "UPDATE lake.freeze_receipts SET settled_home_win = ?, ens_brier = (p_home_ens - ?) ** 2, "
                "mkt_brier = (coalesce(p_home_kalshi, p_home_dk) - ?) ** 2 WHERE game_id = ?", [y, y, y, game_id])


def _receipt_rows(doc: dict[str, Any], proof: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    gid, sport, p, snap = doc["game_id"], doc["sport"], doc["p_home"], doc["market_snapshot"]
    sigma, version = CLOCKS[sport].sigma, model_label(doc)
    parts = attribution(p, doc["training"]["blend_weights"], sigma)
    kalshi, features = snap.get("kalshi"), doc["features"]
    out: list[tuple[str, dict[str, Any]]] = [
        ("freeze_receipts", {
            "game_id": gid, "sport": sport, "model_version": version, "frozen_at_utc": doc["frozen_at_utc"],
            "git_tag": proof["tag"], "receipt_sha256": proof["sha256"], "home": doc["home"], "away": doc["away"],
            "p_home_ens": p["ensemble"], "p_home_kalshi": kalshi["p_home"] if kalshi else None,
            "p_home_dk": snap["dk_p_home_shin"], "mu_margin": parts["mu"], "sigma_margin": sigma}),
        ("pit_features_v3", {
            "game_id": gid, "as_of_utc": doc["as_of_utc"], "sport": sport, "srs_diff": features.get("srs_diff"),
            "hca_pts": pregame_margin(p["home"], sigma), "rest_diff": features.get("rest_diff")}),
        ("submodel_outputs", {
            "game_id": gid, "as_of_utc": doc["as_of_utc"], "model_id": f"{sport}-{version}", "p_elo": p["elo"],
            "p_ridge": p["ridge"], "p_catboost": p["catboost"], "p_xgboost": p["xgboost"], "p_ensemble": p["ensemble"],
            "mu_margin": parts["mu"], "sigma_margin": sigma, "attribution_json": json.dumps(parts)}),
    ]
    if kalshi:
        out.append(("raw_market_ticks", market_tick(gid, snap["captured_at_utc"], "kalshi_freeze", kalshi["bid_home"],
                                                    kalshi["ask_home"], kalshi["p_home"])))
    if snap["dk_p_home_shin"] is not None:
        out.append(("raw_market_ticks", {"game_id": gid, "ts_utc": snap["captured_at_utc"],
                                         "venue": "draftkings_freeze", "vig_free_p": snap["dk_p_home_shin"]}))
    return out


def market_tick(game_id: str, ts: datetime | str, venue: str, bid: float, ask: float, vig_free: float | None,
                volume: float | None = None) -> dict[str, Any]:
    return {"game_id": game_id, "ts_utc": ts, "venue": venue, "yes_bid": bid, "yes_ask": ask,
            "mid": round((bid + ask) / 2, 6), "vig_free_p": vig_free, "spread_cents": round(100 * (ask - bid), 4),
            "volume": volume}
