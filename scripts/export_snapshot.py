#!/usr/bin/env python3
"""Export a read-only market snapshot from the private Fragments backend."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

from snapshot_contract import SnapshotValidationError, publish_snapshot, snapshot_view_payloads
from holding_snapshot import export_holdings, require_preserved_holding_history


def fetch_json(client, path: str):
    response = client.get(path)
    if response.status_code != 200:
        raise RuntimeError(f"{path} returned {response.status_code}: {response.get_data(as_text=True)[:300]}")
    return response.get_json()


def compact_spreads(payload: dict, stride: int = 5) -> dict:
    """Keep special curves; fixed delivery pairs retain every common quote and leg."""
    special_spreads = payload.get("specialSpreads", [])
    for chart in special_spreads:
        compacted = {}
        for year, points in chart.get("seriesByYear", {}).items():
            sampled = []
            for index, point in enumerate(points):
                if chart.get("seasonAxis") == "delivery-year":
                    # Its first date and count describe the complete shared quote
                    # history, not a rolling calendar-year/sampled approximation.
                    sampled.append(dict(point))
                else:
                    if index % stride != 0 and index != len(points) - 1:
                        continue
                    sampled.append({
                        "x": point.get("x", ""),
                        "d": point.get("d", ""),
                        "v": point.get("v"),
                        "instance": point.get("instance", ""),
                    })
            compacted[year] = sampled
        chart["seriesByYear"] = compacted
    payload["monthlySpreads"] = []
    payload["specialSpreads"] = special_spreads
    payload["spreads"] = []
    return payload


def export_klines(client, output_dir: Path, varieties: list[str]) -> dict:
    """Export active concrete-contract K-lines as lazy per-variety payloads."""
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True)

    contract_count = 0
    bar_count = 0
    for index, variety in enumerate(varieties, 1):
        query = urlencode({"variety": variety})
        option_payload = fetch_json(client, f"/api/kline/options?{query}")
        options = option_payload.get("options", [])
        contracts = {}
        for option in options:
            if option.get("kind") != "contract" or not option.get("value"):
                continue
            code = str(option["value"]).upper()
            bars = fetch_json(client, f"/api/kline?{urlencode({'code': code})}")
            contracts[code] = bars
            contract_count += 1
            bar_count += len(bars)

        selected = option_payload.get("selected", {})
        selected_option = next(
            (
                option
                for option in options
                if option.get("kind") == selected.get("kind")
                and option.get("value") == selected.get("value")
            ),
            selected,
        )
        payload = {
            "variety": option_payload.get("variety", variety),
            "selected": selected_option,
            "options": options,
            "contracts": contracts,
        }
        (output_dir / f"{variety}.json").write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        print(
            f"[{index:02d}/{len(varieties):02d}] exported {len(contracts)} K-line contracts for {variety}",
            flush=True,
        )

    return {
        "contracts": contract_count,
        "bars": bar_count,
        "bytes": sum(path.stat().st_size for path in output_dir.glob("*.json")),
    }


def export_spreads(client, output_dir: Path, varieties: list[str]) -> dict:
    """Export seasonal spreads, the four-chart overview and selectable historical near legs."""
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True)
    total_bytes = 0
    fixed_charts = 0
    for index, variety in enumerate(varieties, 1):
        modes = {}
        for mode in ("raw", "adjusted"):
            query = urlencode({"variety": variety, "years": 5, "priceMode": mode, "specialOnly": 1})
            modes[mode] = compact_spreads(fetch_json(client, f"/api/spreads/seasonal?{query}"))
        fixed_query = urlencode({"variety": variety})
        modes["fixedContract"] = fetch_json(
            client,
            f"/api/spreads/fixed-contract?{fixed_query}",
        )
        fixed_charts += len(modes["fixedContract"].get("charts", []))
        path = output_dir / f"{variety}.json"
        path.write_text(
            json.dumps(modes, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        total_bytes += path.stat().st_size
        print(f"[{index:02d}/{len(varieties):02d}] exported spreads for {variety}", flush=True)
    return {"files": len(varieties), "fixedCharts": fixed_charts, "bytes": total_bytes}


def export_cross_spreads(client, output_dir: Path) -> dict:
    """Export the overview eagerly and each combination detail as a lazy static payload."""
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True)

    overview = fetch_json(client, "/api/cross-spreads/overview")
    overview_path = output_dir / "overview.json"
    overview_path.write_text(
        json.dumps(overview, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )

    detail_count = 0
    for chart in overview.get("charts", []):
        code = str(chart.get("code", "")).strip().upper()
        if not code:
            continue
        detail = fetch_json(client, f"/api/cross-spreads/{code}")
        (output_dir / f"{code}.json").write_text(
            json.dumps(detail, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        detail_count += 1

    return {
        "charts": len(overview.get("charts", [])),
        "details": detail_count,
        "bytes": sum(path.stat().st_size for path in output_dir.glob("*.json")),
    }


def _source_client(source_root: Path):
    from dotenv import load_dotenv

    load_dotenv(source_root / ".env")
    os.environ["ACCESS_ANSWER"] = ""
    sys.path.insert(0, str(source_root / "backend"))

    from main import app  # pylint: disable=import-outside-toplevel

    return app.test_client()


def export_snapshot_views(snapshot: dict, data_dir: Path) -> dict:
    """Write per-view slices of the same generation for the lightweight static Adapter."""
    views = snapshot_view_payloads(snapshot)
    batch_dir = data_dir / "kline-batches"
    # A copied older tree can contain symlinks. Refuse them before any write,
    # rather than relying on post-generation validation to protect an outside target.
    for path in (data_dir, batch_dir, *(data_dir / relative for relative in views)):
        if path.is_symlink():
            raise SnapshotValidationError(f"snapshot view output must not be a symlink: {path}")
    if batch_dir.exists():
        shutil.rmtree(batch_dir)
    for relative, payload in views.items():
        path = data_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return {"files": len(views), "bytes": sum((data_dir / relative).stat().st_size for relative in views)}


def _generate_snapshot(client, output: Path) -> dict:
    config = fetch_json(client, "/api/commodity-config")
    contract_batch = fetch_json(client, "/api/klines/batch?days=999&kind=contract")
    continuous_batch = fetch_json(client, "/api/klines/batch?days=999&kind=dominant_continuous")
    term_matrix = fetch_json(client, "/api/term-structure/matrix")

    varieties = [
        str(item.get("code", "")).upper()
        for item in config.get("items", [])
        if item.get("enabled", True) and item.get("code")
    ]
    kline_report = export_klines(client, output.parent / "klines", varieties)
    spread_report = export_spreads(client, output.parent / "spreads", varieties)
    cross_spread_report = export_cross_spreads(client, output.parent / "cross-spreads")
    holding_report = export_holdings(output.parent / "holdings", varieties, term_matrix["latestDate"])

    generated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    payload = {
        "meta": {
            "generatedAt": generated_at,
            "latestDate": term_matrix.get("latestDate", ""),
        },
        "commodityConfig": config,
        "klineBatches": {
            "contract": contract_batch,
            "dominant_continuous": continuous_batch,
        },
        "termStructureMatrix": term_matrix,
        "holdings": {key: holding_report[key] for key in ("formatVersion", "latestDate", "varieties")},
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    view_report = export_snapshot_views(payload, output.parent)
    return {
        "output": str(output),
        "bytes": (
            output.stat().st_size
            + spread_report["bytes"]
            + cross_spread_report["bytes"]
            + kline_report["bytes"]
            + view_report["bytes"]
            + holding_report["bytes"]
        ),
        "latestDate": payload["meta"]["latestDate"],
        "varieties": len(varieties),
        "klines": kline_report,
        "spreads": spread_report,
        "crossSpreads": cross_spread_report,
        "views": view_report,
        "holdings": holding_report,
    }


def export_snapshot(source_root: Path, output: Path) -> dict:
    if output.name != "snapshot.json":
        raise ValueError("Public Snapshot output must be named snapshot.json")
    client = _source_client(source_root)
    def generate(stage):
        report = _generate_snapshot(client, stage / output.name)
        require_preserved_holding_history(output.parent / "holdings", stage / "holdings")
        return report

    report = publish_snapshot(output.parent, generate)
    return {**report, "output": str(output)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "public" / "data" / "snapshot.json",
    )
    args = parser.parse_args()
    report = export_snapshot(args.source_root.resolve(), args.output.resolve())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
