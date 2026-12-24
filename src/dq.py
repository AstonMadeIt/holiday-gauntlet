"""Data-quality gates backed by DuckDB, with a circuit breaker.

Every check runs and is logged before the breaker trips, so one failure never hides another.
A tripped gate raises ``DQCircuitBreakerError``; callers must not catch it to carry on.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import duckdb
import polars as pl

from src.team_xref import SPORTS, known_keys
from src.telemetry import RunLogger, StageRecord


class DQCircuitBreakerError(RuntimeError):
    """At least one data-quality check failed. ``violations`` maps check name to detail."""

    def __init__(self, gate: str, violations: dict[str, str]) -> None:
        self.gate, self.violations = gate, violations
        super().__init__(f"DQ gate '{gate}' tripped: " + "; ".join(f"{k}: {v}" for k, v in violations.items()))


@dataclass(frozen=True)
class Contract:
    """Declarative expectations for one table."""

    name: str
    types: dict[str, str]
    non_null: tuple[str, ...]
    unique: tuple[str, ...] = ("game_uid",)
    probabilities: tuple[str, ...] = ()
    before: tuple[tuple[str, str], ...] = ()
    """Pairs ``(earlier, later)`` that must be strictly increasing. NULLs are governed by non_null."""
    team_columns: tuple[str, ...] = ()
    finite: tuple[str, ...] = ()
    ranges: tuple[tuple[str, float, float], ...] = ()
    """Inclusive plausibility bounds ``(column, low, high)``; NULLs pass."""
    min_rows: int = 1


@dataclass
class GateReport:
    gate: str
    rows: int
    checks: list[str] = field(default_factory=list)
    violations: dict[str, str] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return not self.violations


TS = "TIMESTAMP WITH TIME ZONE"
_CORE = {"game_uid": "VARCHAR", "sport": "VARCHAR", "start_utc": TS, "as_of_utc": TS,
         "home_key": "VARCHAR", "away_key": "VARCHAR"}

RUNGS = ("home", "elo", "ridge", "catboost", "xgboost", "ensemble")

# Offensive efficiency units: NBA points per 100 possessions, CFB yards per play, NFL and NCAAM points.
_EFF_RANGE = {"nba": (60.0, 180.0), "cfb": (0.0, 20.0), "nfl": (0.0, 80.0), "ncaam": (0.0, 200.0)}


def games_contract(sport: str) -> Contract:
    """Contract for normalised games, including plausibility bounds on the efficiency inputs."""
    low, high = _EFF_RANGE[sport]
    return Contract(
        "games", {"game_uid": "VARCHAR", "sport": "VARCHAR", "start_utc": TS, "completed_at": TS,
                  "home_score": "DOUBLE", "away_score": "DOUBLE"},
        non_null=("game_uid", "sport", "season", "start_utc", "completed_at", "home_key", "away_key", "neutral"),
        before=(("start_utc", "completed_at"),),
        ranges=(("home_eff", low, high), ("away_eff", low, high), ("home_score", 0, 250), ("away_score", 0, 250)),
    )


FEATURES = Contract(
    "features", {**_CORE, "elo_diff": "DOUBLE", "elo_prob": "DOUBLE", "neutral": "DOUBLE"},
    non_null=(*_CORE, "elo_diff", "elo_prob", "neutral"), probabilities=("elo_prob",),
    before=(("as_of_utc", "start_utc"), ("last_input_utc", "as_of_utc")),
    team_columns=("home_key", "away_key"), finite=("elo_diff",),
)
FREEZE = Contract(
    "freeze", {**_CORE, **{f"p_{r}": "DOUBLE" for r in RUNGS}},
    non_null=(*_CORE, *(f"p_{r}" for r in RUNGS)), probabilities=tuple(f"p_{r}" for r in RUNGS),
    before=(("as_of_utc", "start_utc"), ("last_input_utc", "as_of_utc")),
    team_columns=("home_key", "away_key"),
)
MARKET = Contract(
    "market", {"game_uid": "VARCHAR", "sport": "VARCHAR", "start_utc": TS, "captured_at_utc": TS,
               "p_home_devig": "DOUBLE"},
    non_null=("game_uid", "sport", "start_utc", "captured_at_utc", "p_home_devig"),
    probabilities=("p_home_devig",), before=(("captured_at_utc", "start_utc"),),
)


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def evaluate(frame: pl.DataFrame, contract: Contract) -> GateReport:
    """Run every check in the contract against ``frame`` and return the report without raising."""
    con = duckdb.connect()
    try:
        con.execute("SET TimeZone='UTC'")
        con.register("t", frame.to_arrow())
        actual = {r[0]: r[1] for r in con.execute("DESCRIBE t").fetchall()}
        report = GateReport(contract.name, frame.height)

        def check(name: str, detail: str | None) -> None:
            report.checks.append(name)
            if detail:
                report.violations[name] = detail

        def count(where: str) -> int:
            row = con.execute(f"SELECT count(*) FROM t WHERE {where}").fetchone()
            return int(row[0]) if row else 0

        check("min_rows", None if frame.height >= contract.min_rows else f"{frame.height} < {contract.min_rows}")
        required = {
            *contract.types, *contract.non_null, *contract.unique, *contract.probabilities,
            *contract.team_columns, *contract.finite, *(r[0] for r in contract.ranges),
            *(c for pair in contract.before for c in pair),
        }
        missing = sorted(required - actual.keys())
        check("columns_present", f"missing {missing}" if missing else None)
        wrong = {c: f"{actual[c]} != {t}" for c, t in contract.types.items() if c in actual and actual[c] != t}
        check("schema_types", str(wrong) if wrong else None)
        if missing or wrong:
            return report  # value checks are meaningless on a broken schema

        for col in contract.non_null:
            n = count(f"{_q(col)} IS NULL")
            check(f"non_null:{col}", f"{n} null" if n else None)
        for col in contract.probabilities:
            # NaN sorts above every number in DuckDB, so the upper bound also rejects it.
            n = count(f"{_q(col)} IS NOT NULL AND NOT ({_q(col)} > 0 AND {_q(col)} < 1)")
            check(f"probability:{col}", f"{n} outside (0,1)" if n else None)
        for col in contract.finite:
            n = count(f"NOT isfinite({_q(col)})")
            check(f"finite:{col}", f"{n} non-finite" if n else None)
        for col, low, high in contract.ranges:
            n = count(f"{_q(col)} IS NOT NULL AND NOT ({_q(col)} BETWEEN {low} AND {high})")
            check(f"range:{col}", f"{n} outside [{low}, {high}]" if n else None)
        for early, late in contract.before:
            n = count(f"{_q(early)} >= {_q(late)}")
            check(f"temporal:{early}<{late}", f"{n} not strictly before" if n else None)
        if contract.unique:
            cols = ", ".join(_q(c) for c in contract.unique)
            n = len(con.execute(f"SELECT 1 FROM t GROUP BY {cols} HAVING count(*) > 1").fetchall())
            check(f"unique:{','.join(contract.unique)}", f"{n} duplicated keys" if n else None)
        for col in contract.team_columns:
            pairs = con.execute(f"SELECT DISTINCT sport, {_q(col)} FROM t").fetchall()
            unknown = sorted(f"{s}:{k}" for s, k in pairs if s not in SPORTS or k not in known_keys(s))
            check(f"xref:{col}", f"not in crosswalk {unknown[:10]}" if unknown else None)
        return report
    finally:
        con.close()


def run_gate(data: pl.DataFrame | Path, contract: Contract, logger: RunLogger | None = None,
             sport: str | None = None) -> GateReport:
    """Evaluate a frame or Parquet file, log one structured event and raise on any violation."""
    logger = logger or RunLogger()
    with logger.stage(f"dq:{contract.name}", sport) as rec:
        assert isinstance(rec, StageRecord)
        frame = pl.read_parquet(data) if isinstance(data, Path) else data
        report = evaluate(frame, contract)
        rec.row_count = report.rows
        rec.extra = {"checks": len(report.checks), "violations": report.violations}
        if not report.passed:
            raise DQCircuitBreakerError(contract.name, report.violations)
    return report
