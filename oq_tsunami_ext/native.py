from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd


MAX_NATIVE_PLOT_IDS = 10


@dataclass(frozen=True)
class RatesMatrix:
    eids: np.ndarray
    samples: list[str]
    rates: np.ndarray


def read_event_rates_wide_csv(path: Path) -> RatesMatrix:
    df = pd.read_csv(path)
    if "eid" not in df.columns:
        raise ValueError("event rates CSV must contain an 'eid' column")
    samples = [c for c in df.columns if c != "eid"]
    if not samples:
        raise ValueError("event rates CSV must contain at least one sample column")
    eids = df["eid"].to_numpy(dtype=np.int64)
    if len(np.unique(eids)) != len(eids):
        raise ValueError("event rates CSV contains duplicate eid values")
    rates = df[samples].to_numpy(dtype=float)
    if not np.isfinite(rates).all():
        raise ValueError("event rates CSV contains non-finite rates")
    if (rates < 0).any():
        raise ValueError("event rates CSV contains negative rates")
    return RatesMatrix(eids=eids, samples=samples, rates=rates)


def normalize_risk_by_event(df: pd.DataFrame) -> pd.DataFrame:
    if "eid" not in df.columns:
        if "event_id" in df.columns:
            df = df.rename(columns={"event_id": "eid"})
        else:
            raise RuntimeError("Cannot find event id column in risk_by_event")
    if "loss" not in df.columns:
        for cand in ("value", "losses"):
            if cand in df.columns:
                df = df.rename(columns={cand: "loss"})
                break
        else:
            raise RuntimeError("Cannot find loss column in risk_by_event")
    for col in ("agg_id", "loss_id", "eid", "loss"):
        if col not in df.columns:
            raise RuntimeError(f"Cannot find {col!r} column in risk_by_event")
    return df


def _map_event_positions(df: pd.DataFrame, ratesm: RatesMatrix) -> pd.DataFrame:
    eid_to_pos = {eid: i for i, eid in enumerate(ratesm.eids)}
    eids_loss = df["eid"].to_numpy(dtype=np.int64)
    pos = np.array([eid_to_pos.get(eid, -1) for eid in eids_loss], dtype=int)
    if np.any(pos < 0):
        missing = int(np.sum(pos < 0))
        raise ValueError(
            f"{missing} eids found in risk_by_event are missing from event_rates_file"
        )
    df = df.copy()
    df["_rates_pos"] = pos
    return df


def weighted_aal(losses: np.ndarray, rates: np.ndarray) -> float:
    return float(np.sum(losses * rates))


def ep_loss_from_rates(
    losses: np.ndarray,
    rates: np.ndarray,
    return_periods: Iterable[float],
) -> np.ndarray:
    order = np.argsort(losses)[::-1]
    sorted_losses = losses[order]
    sorted_rates = rates[order]
    cum_rates = np.cumsum(sorted_rates)
    total_rate = cum_rates[-1] if len(cum_rates) else 0.0
    out = []
    for rp in return_periods:
        target_rate = 1.0 / float(rp)
        if target_rate > total_rate:
            out.append(0.0)
        elif target_rate <= cum_rates[0]:
            out.append(float(sorted_losses[0]))
        else:
            out.append(float(np.interp(target_rate, cum_rates, sorted_losses)))
    return np.array(out, dtype=float)


def compute_tsunami_metrics(
    risk_by_event: pd.DataFrame,
    ratesm: RatesMatrix,
    return_periods: Iterable[float],
    investigation_time: float = 1.0,
    portfolio_agg_id: int | None = None,
):
    df = _map_event_positions(normalize_risk_by_event(risk_by_event), ratesm)
    if portfolio_agg_id is not None:
        portfolio = df[df["agg_id"] == portfolio_agg_id].copy()
        aggregates = df[df["agg_id"] != portfolio_agg_id].copy()
        if portfolio.empty:
            raise ValueError(
                f"risk_by_event has no portfolio rows with agg_id={portfolio_agg_id}"
            )
    else:
        aggregates = df
        portfolio = (
            df.groupby(["eid", "loss_id", "_rates_pos"], as_index=False, sort=False)
            ["loss"].sum()
        )
        portfolio["agg_id"] = -1
        portfolio = portfolio[["eid", "agg_id", "loss_id", "loss", "_rates_pos"]]

    portfolio_metrics = _compute_group_metrics(
        portfolio, ratesm, return_periods, investigation_time)
    aggregate_metrics = _compute_group_metrics(
        aggregates, ratesm, return_periods, investigation_time)
    return (*aggregate_metrics, *portfolio_metrics)


def _compute_group_metrics(
    df: pd.DataFrame,
    ratesm: RatesMatrix,
    return_periods: Iterable[float],
    investigation_time: float,
):
    return_periods = [float(rp) for rp in return_periods]
    aals_rows = []
    curve_rows = []

    for (agg_id, loss_id), g in df.groupby(["agg_id", "loss_id"], sort=False):
        losses = g["loss"].to_numpy(dtype=float)
        rates_for_rows = ratesm.rates[g["_rates_pos"].to_numpy(dtype=int), :]
        aals = (losses[:, None] * rates_for_rows).sum(axis=0)
        for si, sample in enumerate(ratesm.samples):
            sample_rates = rates_for_rows[:, si]
            ep_losses = ep_loss_from_rates(losses, sample_rates, return_periods)
            aals_rows.append(
                {
                    "agg_id": int(agg_id),
                    "loss_id": int(loss_id),
                    "sample": sample,
                    "aal": float(aals[si]),
                }
            )
            for rp, loss in zip(return_periods, ep_losses):
                curve_rows.append(
                    {
                        "agg_id": int(agg_id),
                        "loss_id": int(loss_id),
                        "sample": sample,
                        "return_period": float(rp),
                        "poe": float(1.0 - np.exp(-investigation_time / rp)),
                        "loss": float(loss),
                    }
                )

    aals = pd.DataFrame(aals_rows)
    curves = pd.DataFrame(curve_rows)
    aal_stats = _stats(aals, "aal", ["agg_id", "loss_id"])
    curve_stats = _stats(
        curves, "loss", ["agg_id", "loss_id", "return_period", "poe"])
    return aals, aal_stats, curves, curve_stats


def _stats(df: pd.DataFrame, valcol: str, bycols: list[str]) -> pd.DataFrame:
    return df.groupby(bycols, sort=False)[valcol].agg(
        mean="mean",
        p05=lambda x: np.quantile(x, 0.05),
        p16=lambda x: np.quantile(x, 0.16),
        p50=lambda x: np.quantile(x, 0.50),
        p84=lambda x: np.quantile(x, 0.84),
        p95=lambda x: np.quantile(x, 0.95),
    ).reset_index()


def write_csv_outputs(export_dir: Path, aals, aal_stats, curves, curve_stats,
                      portfolio_aals=None, portfolio_aal_stats=None,
                      portfolio_curves=None, portfolio_curve_stats=None,
                      prefix: str = "tsunami"):
    export_dir.mkdir(parents=True, exist_ok=True)
    aals.to_csv(export_dir / f"{prefix}_aal_sample.csv", index=False)
    aal_stats.to_csv(export_dir / f"{prefix}_aal_stats.csv", index=False)
    curves.to_csv(export_dir / f"{prefix}_aggcurves_sample.csv", index=False)
    curve_stats.to_csv(export_dir / f"{prefix}_aggcurves_stats.csv", index=False)
    if portfolio_aals is not None:
        portfolio_aals.to_csv(
            export_dir / f"{prefix}_portfolio_aal_sample.csv", index=False)
        portfolio_aal_stats.to_csv(
            export_dir / f"{prefix}_portfolio_aal_stats.csv", index=False)
        portfolio_curves.to_csv(
            export_dir / f"{prefix}_portfolio_curves_sample.csv", index=False)
        portfolio_curve_stats.to_csv(
            export_dir / f"{prefix}_portfolio_curves_stats.csv", index=False)


def _format_money(value):
    sign = "-" if value < 0 else ""
    value = abs(float(value))
    for suffix, scale in (("T", 1e12), ("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if value >= scale:
            scaled = value / scale
            if scaled < 10:
                return f"{sign}{scaled:.2f}{suffix}"
            if scaled < 100:
                return f"{sign}{scaled:.1f}{suffix}"
            return f"{sign}{scaled:.0f}{suffix}"
    if value == 0:
        return "0"
    if value < 1:
        return f"{sign}{value:.2g}"
    return f"{sign}{value:.0f}"


def _format_ratio(value):
    value = float(value)
    percent = value * 100.0
    if abs(percent) < 0.01 and percent:
        return f"{percent:.2e}%"
    if abs(percent) < 1:
        return f"{percent:.3f}%"
    if abs(percent) < 10:
        return f"{percent:.2f}%"
    return f"{percent:.1f}%"


def _loss_axis_floor(values):
    vals = np.asarray(values, dtype=float)
    vals = vals[np.isfinite(vals) & (vals > 0)]
    if len(vals) == 0:
        return 0.0
    if vals.max() / vals.min() >= 100:
        return max(vals.min() * 0.5, vals.max() * 1e-6)
    return 0.0


def _read_array(obj):
    try:
        return obj[()]
    except Exception:
        try:
            return obj[:]
        except Exception:
            return np.asarray(obj)


def _find_first(parent: ET.Element, name: str) -> ET.Element | None:
    return parent.find(f".//{{*}}{name}")


def _resolve_path(path: str | Path, base: Path) -> Path:
    resolved = Path(path)
    if resolved.is_absolute():
        return resolved
    return base / resolved


def exposure_xml_from_oqparam(oq) -> Path | None:
    inputs = getattr(oq, "inputs", {}) or {}
    exposure_files = inputs.get("exposure")
    if exposure_files is None:
        exposure_files = getattr(oq, "exposure_file", None)
    if not exposure_files:
        return None
    if isinstance(exposure_files, (list, tuple)):
        if not exposure_files:
            return None
        exposure_file = exposure_files[0]
    else:
        exposure_file = exposure_files
    base_path = Path(getattr(oq, "base_path", None) or ".")
    return _resolve_path(exposure_file, base_path)


def exposure_value_from_nrml(exposure_xml: Path, loss_type: str = "structural") -> float:
    tree = ET.parse(exposure_xml)
    root = tree.getroot()
    exposure_model = _find_first(root, "exposureModel")
    if exposure_model is None:
        raise ValueError(f"{exposure_xml} has no exposureModel")

    cost_types = {}
    for node in exposure_model.findall(".//{*}costType"):
        name = node.attrib.get("name")
        cost_type = node.attrib.get("type")
        if name and cost_type:
            cost_types[name] = cost_type
    cost_type = cost_types.get(loss_type)
    if cost_type is None:
        raise ValueError(f"{exposure_xml} has no costType for {loss_type!r}")

    fields = {}
    for node in exposure_model.findall(".//{*}field"):
        oq_name = node.attrib.get("oq")
        input_name = node.attrib.get("input")
        if oq_name and input_name:
            fields[oq_name] = input_name
    loss_col = fields.get(loss_type)
    if loss_col is None:
        raise ValueError(f"{exposure_xml} has no exposure field for {loss_type!r}")
    number_col = fields.get("number")
    area_col = fields.get("area")

    asset_nodes = exposure_model.findall(".//{*}assets")
    asset_paths = [
        _resolve_path(node.text.strip(), exposure_xml.parent)
        for node in asset_nodes
        if node.text and node.text.strip()
    ]
    if not asset_paths:
        raise ValueError(f"{exposure_xml} has no assets CSV reference")

    total = 0.0
    for asset_path in asset_paths:
        usecols = [loss_col]
        if number_col and number_col not in usecols:
            usecols.append(number_col)
        if area_col and area_col not in usecols:
            usecols.append(area_col)
        df = pd.read_csv(asset_path, usecols=usecols)
        cost = pd.to_numeric(df[loss_col], errors="coerce").fillna(0.0)
        if cost_type == "aggregated":
            values = cost
        elif cost_type == "per_asset":
            number = (
                pd.to_numeric(df[number_col], errors="coerce").fillna(1.0)
                if number_col else 1.0
            )
            values = cost * number
        elif cost_type == "per_area":
            if area_col is None:
                raise ValueError(f"{exposure_xml} has per_area costs but no area field")
            area = pd.to_numeric(df[area_col], errors="coerce").fillna(0.0)
            values = cost * area
            if cost_types.get("area") == "per_asset":
                number = (
                    pd.to_numeric(df[number_col], errors="coerce").fillna(1.0)
                    if number_col else 1.0
                )
                values = values * number
        else:
            raise ValueError(f"Unsupported cost type {cost_type!r} for {loss_type!r}")
        total += float(values.sum())
    return total


def infer_total_exposure_value(dstore, loss_type: str = "structural") -> float | None:
    """
    Infer the portfolio exposure value from an OpenQuake datastore.

    Prefer the full exposure CSV referenced by the original exposure NRML file,
    since ``agg_values`` and ``assetcol`` can contain only assets associated to
    the imported hazard site collection. Fall back to ``agg_values`` and finally
    ``assetcol/array/value-<loss_type>``.
    """
    try:
        oq = dstore["oqparam"]
        exposure_xml = exposure_xml_from_oqparam(oq)
        if exposure_xml is not None:
            return exposure_value_from_nrml(exposure_xml, loss_type)
    except Exception:
        pass

    try:
        if "agg_values" in dstore:
            agg_values = _read_array(dstore["agg_values"])
            if agg_values.dtype.names and loss_type in agg_values.dtype.names:
                return float(agg_values[loss_type][-1])
    except Exception:
        pass

    field = f"value-{loss_type}"
    try:
        if "assetcol/array" in dstore:
            asset_array = _read_array(dstore["assetcol/array"])
            if asset_array.dtype.names and field in asset_array.dtype.names:
                return float(asset_array[field].sum())
    except Exception:
        pass
    return None


def plot_outputs(export_dir: Path, aal_stats, curve_stats,
                 portfolio_aal_stats=None, portfolio_curve_stats=None,
                 loss_ratio_denominator: float | None = None):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    from matplotlib.ticker import FuncFormatter

    def limit_plot_ids(stats, group_col, filename):
        ids = sorted(pd.unique(stats[group_col]))
        if len(ids) <= MAX_NATIVE_PLOT_IDS:
            return stats
        keep = ids[:MAX_NATIVE_PLOT_IDS]
        logging.warning(
            "%s has %d %s ids to plot; plotting first %d ids only: %s",
            filename,
            len(ids),
            group_col,
            MAX_NATIVE_PLOT_IDS,
            ", ".join(map(str, keep)),
        )
        return stats[stats[group_col].isin(keep)]

    def plot_aal_bars(stats, group_col, filename, title, xlabel, color, scale=1.0):
        stats = limit_plot_ids(stats, group_col, filename)
        stats = stats.sort_values(group_col)
        x = np.arange(len(stats))
        fig, ax = plt.subplots(figsize=(8, 5), constrained_layout=True)
        y = stats["mean"].to_numpy(dtype=float) / scale
        p05 = stats["p05"].to_numpy(dtype=float) / scale
        p95 = stats["p95"].to_numpy(dtype=float) / scale
        yerr = np.vstack([np.maximum(y - p05, 0), np.maximum(p95 - y, 0)])
        labels = [str(v) for v in stats[group_col]]
        ax.bar(x, y, color=color, edgecolor="black", linewidth=0.8)
        ax.errorbar(x, y, yerr=yerr, fmt="none", ecolor="black", capsize=5)
        ax.set_xticks(x, labels)
        ax.set_xlabel(xlabel)
        ax.set_ylabel("Annual average loss ratio" if scale != 1.0 else "Annual average loss")
        ax.yaxis.set_major_formatter(
            FuncFormatter(lambda v, _pos: _format_ratio(v))
            if scale != 1.0 else
            FuncFormatter(lambda v, _pos: _format_money(v))
        )
        ax.set_title(title)
        ax.grid(axis="y", alpha=0.25)
        fig.savefig(export_dir / filename, dpi=180)
        plt.close(fig)

    def plot_ep_curves(stats, group_col, filename, title, label_prefix, scale=1.0):
        stats = limit_plot_ids(stats, group_col, filename)
        fig, ax = plt.subplots(figsize=(8, 5), constrained_layout=True)
        axis_values = []
        groups = [(group_id, g.sort_values("return_period"))
                  for group_id, g in stats.groupby(group_col, sort=False)]
        for _group_id, g in groups:
            for col in ("mean", "p05", "p16", "p50", "p84", "p95"):
                if col in g:
                    axis_values.extend(g[col].to_numpy(dtype=float) / scale)
        floor = _loss_axis_floor(axis_values)

        def display_values(values):
            values = np.asarray(values, dtype=float) / scale
            if floor > 0:
                return np.maximum(values, floor)
            return np.maximum(values, 0.0)

        for group_id, g in groups:
            g = g.sort_values("return_period")
            x = g["return_period"].to_numpy(dtype=float)
            mean = display_values(g["mean"])
            p05 = display_values(g["p05"])
            p95 = display_values(g["p95"])
            line, = ax.plot(x, mean, marker="o", label=f"{label_prefix}={group_id}")
            color = line.get_color()
            if "p50" in g:
                p50 = display_values(g["p50"])
                ax.plot(x, p50, color=color, linestyle="-.", linewidth=1.5, alpha=0.9)
            ax.fill_between(x, p05, p95, color=color, alpha=0.10)
            ax.plot(x, p05, color=color, linestyle="--", linewidth=0.9, alpha=0.65)
            ax.plot(x, p95, color=color, linestyle="--", linewidth=0.9, alpha=0.65)
            if {"p16", "p84"}.issubset(g.columns):
                p16 = display_values(g["p16"])
                p84 = display_values(g["p84"])
                ax.fill_between(x, p16, p84, color=color, alpha=0.22)
                ax.plot(x, p16, color=color, linestyle=":", linewidth=1.1, alpha=0.8)
                ax.plot(x, p84, color=color, linestyle=":", linewidth=1.1, alpha=0.8)
        ax.set_xscale("log")
        vals = np.asarray(axis_values, dtype=float)
        vals = vals[np.isfinite(vals) & (vals > 0)]
        if floor > 0 and len(vals):
            ax.set_yscale("log")
            ax.set_ylim(bottom=floor, top=vals.max() * 1.35)
        else:
            ax.set_ylim(bottom=0)
        ax.set_xlabel("Return period")
        ax.set_ylabel("Loss ratio" if scale != 1.0 else "Loss")
        ax.yaxis.set_major_formatter(
            FuncFormatter(lambda v, _pos: _format_ratio(v))
            if scale != 1.0 else
            FuncFormatter(lambda v, _pos: _format_money(v))
        )
        ax.set_title(title)
        ax.grid(True, which="both", alpha=0.25)
        handles, labels = ax.get_legend_handles_labels()
        handles.extend([
            Line2D([0], [0], color="black", linestyle="-.", linewidth=1.5,
                   label="p50"),
            Line2D([0], [0], color="black", linestyle="--", linewidth=1,
                   label="p05/p95"),
            Line2D([0], [0], color="black", linestyle=":", linewidth=1.2,
                   label="p16/p84"),
        ])
        labels.extend(["p50", "p05/p95", "p16/p84"])
        ax.legend(handles, labels, frameon=False)
        fig.savefig(export_dir / filename, dpi=180)
        plt.close(fig)

    plot_aal_bars(
        aal_stats, "agg_id", "tsunami_aal_by_aggregation.png",
        "Tsunami AAL by aggregation", "agg_id", "#4c78a8")
    plot_ep_curves(
        curve_stats, "agg_id", "tsunami_ep_loss_by_return_period.png",
        "Tsunami EP loss by return period", "agg_id")

    if portfolio_aal_stats is not None:
        plot_aal_bars(
            portfolio_aal_stats, "loss_id", "tsunami_portfolio_aal.png",
            "Tsunami portfolio AAL", "loss_id", "#72b7b2")
        plot_ep_curves(
            portfolio_curve_stats, "loss_id",
            "tsunami_portfolio_ep_loss_by_return_period.png",
            "Tsunami portfolio EP loss by return period", "loss_id")

    if loss_ratio_denominator is not None:
        denom = float(loss_ratio_denominator)
        if denom <= 0:
            raise ValueError("loss_ratio_denominator must be positive")
        plot_aal_bars(
            aal_stats, "agg_id", "tsunami_aal_loss_ratio_by_aggregation.png",
            "Tsunami AAL loss ratio by aggregation", "agg_id", "#4c78a8", denom)
        plot_ep_curves(
            curve_stats, "agg_id",
            "tsunami_ep_loss_ratio_by_return_period.png",
            "Tsunami EP loss ratio by return period", "agg_id", denom)
        if portfolio_aal_stats is not None:
            plot_aal_bars(
                portfolio_aal_stats, "loss_id", "tsunami_portfolio_aal_loss_ratio.png",
                "Tsunami portfolio AAL loss ratio", "loss_id", "#72b7b2", denom)
            plot_ep_curves(
                portfolio_curve_stats, "loss_id",
                "tsunami_portfolio_ep_loss_ratio_by_return_period.png",
                "Tsunami portfolio EP loss ratio by return period", "loss_id", denom)


def main(
    dstore,
    event_rates_file,
    plot=True,
    export_dir=None,
    plot_loss_ratio=False,
    total_exposure_value=None,
    loss_type="structural",
):
    oq = dstore["oqparam"]
    base_path = Path(getattr(oq, "base_path", None) or ".")
    rates_path = Path(event_rates_file)
    if not rates_path.is_absolute():
        rates_path = base_path / rates_path
    ratesm = read_event_rates_wide_csv(rates_path)
    rbe = dstore.read_df("risk_by_event")
    return_periods = getattr(oq, "return_periods", None)
    if return_periods is None or len(return_periods) == 0:
        return_periods = [10, 50, 100, 250, 500]
    investigation_time = (
        getattr(oq, "risk_investigation_time", None) or
        getattr(oq, "investigation_time", None) or 1.0
    )
    portfolio_agg_id = int(dstore["risk_by_event"].attrs.get("K", 0))
    (aals, aal_stats, curves, curve_stats,
     portfolio_aals, portfolio_aal_stats,
     portfolio_curves, portfolio_curve_stats) = compute_tsunami_metrics(
         rbe, ratesm, return_periods, investigation_time, portfolio_agg_id)

    for key in [
        "tsunami_aal",
        "tsunami_aggcurves",
        "tsunami_portfolio_aal",
        "tsunami_portfolio_curves",
    ]:
        if key in dstore:
            del dstore[key]

    for key, df in [
        ("tsunami_aal_sample", aals),
        ("tsunami_aal_stats", aal_stats),
        ("tsunami_aggcurves_sample", curves),
        ("tsunami_aggcurves_stats", curve_stats),
        ("tsunami_portfolio_aal_sample", portfolio_aals),
        ("tsunami_portfolio_aal_stats", portfolio_aal_stats),
        ("tsunami_portfolio_curves_sample", portfolio_curves),
        ("tsunami_portfolio_curves_stats", portfolio_curve_stats),
    ]:
        if key in dstore:
            del dstore[key]
        dstore.create_df(key, df, "gzip")

    outdir_value = export_dir if export_dir is not None else (
        getattr(oq, "export_dir", None) or ".")
    outdir = Path(outdir_value)
    if not outdir.is_absolute():
        outdir = base_path / outdir
    write_csv_outputs(
        outdir, aals, aal_stats, curves, curve_stats,
        portfolio_aals, portfolio_aal_stats,
        portfolio_curves, portfolio_curve_stats)
    if plot:
        ratio_denominator = None
        if plot_loss_ratio or total_exposure_value is not None:
            ratio_denominator = (
                float(total_exposure_value)
                if total_exposure_value is not None
                else infer_total_exposure_value(dstore, loss_type)
            )
            if ratio_denominator is None:
                raise ValueError(
                    "Cannot infer total exposure value for loss-ratio plots; "
                    "pass total_exposure_value in postrisk_args"
                )
        plot_outputs(
            outdir, aal_stats, curve_stats,
            portfolio_aal_stats, portfolio_curve_stats,
            loss_ratio_denominator=ratio_denominator)
    return {
        "tsunami_aal_sample": len(aals),
        "tsunami_aggcurves_sample": len(curves),
        "tsunami_portfolio_aal_sample": len(portfolio_aals),
        "tsunami_portfolio_curves_sample": len(portfolio_curves),
        "export_dir": str(outdir),
    }
