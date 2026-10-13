import numpy as np
import pandas as pd
import pytest

from oq_tsunami_ext.native import (
    compute_tsunami_metrics,
    ep_loss_from_rates,
    exposure_value_from_nrml,
    infer_total_exposure_value,
    plot_outputs,
    read_event_rates_wide_csv,
    write_csv_outputs,
)


def test_read_event_rates_rejects_negative_rates(tmp_path):
    path = tmp_path / "rates.csv"
    path.write_text("eid,s0\n1,-0.1\n")
    with pytest.raises(ValueError, match="negative"):
        read_event_rates_wide_csv(path)


def test_compute_tsunami_metrics_aal_and_ep():
    risk_by_event = pd.DataFrame({
        "event_id": [0, 1],
        "agg_id": [0, 0],
        "loss_id": [3, 3],
        "loss": [100.0, 50.0],
    })
    rates = pd.DataFrame({"eid": [0, 1], "s0": [0.01, 0.02]})
    ratesm = type("Rates", (), {
        "eids": rates.eid.to_numpy(),
        "samples": ["s0"],
        "rates": rates[["s0"]].to_numpy(),
    })()

    (aals, aal_stats, curves, curve_stats,
     portfolio_aals, portfolio_aal_stats,
     portfolio_curves, portfolio_curve_stats) = compute_tsunami_metrics(
         risk_by_event, ratesm, [50], 1.0)

    assert aals.loc[0, "aal"] == pytest.approx(2.0)
    assert aal_stats.loc[0, "mean"] == pytest.approx(2.0)
    assert curves.loc[0, "loss"] == pytest.approx(75.0)
    assert curve_stats.loc[0, "mean"] == pytest.approx(75.0)
    assert portfolio_aals.loc[0, "agg_id"] == -1
    assert portfolio_aals.loc[0, "aal"] == pytest.approx(2.0)
    assert portfolio_aal_stats.loc[0, "mean"] == pytest.approx(2.0)
    assert portfolio_curves.loc[0, "loss"] == pytest.approx(75.0)
    assert portfolio_curve_stats.loc[0, "mean"] == pytest.approx(75.0)


def test_epistemic_stats_include_p50_and_inner_percentiles():
    risk_by_event = pd.DataFrame({
        "event_id": [0],
        "agg_id": [0],
        "loss_id": [3],
        "loss": [100.0],
    })
    ratesm = type("Rates", (), {
        "eids": np.array([0]),
        "samples": ["s0", "s1", "s2"],
        "rates": np.array([[0.01, 0.03, 0.05]]),
    })()

    (_aals, aal_stats, _curves, curve_stats,
     _portfolio_aals, portfolio_aal_stats,
     _portfolio_curves, portfolio_curve_stats) = compute_tsunami_metrics(
         risk_by_event, ratesm, [50], 1.0)

    expected_columns = {"mean", "p05", "p16", "p50", "p84", "p95"}
    assert expected_columns.issubset(aal_stats.columns)
    assert expected_columns.issubset(curve_stats.columns)
    assert expected_columns.issubset(portfolio_aal_stats.columns)
    assert expected_columns.issubset(portfolio_curve_stats.columns)
    assert "median" not in aal_stats.columns
    assert aal_stats.loc[0, "p50"] == pytest.approx(3.0)
    assert aal_stats.loc[0, "p16"] == pytest.approx(1.64)
    assert aal_stats.loc[0, "p84"] == pytest.approx(4.36)


def test_csv_outputs_name_sample_tables_explicitly(tmp_path):
    sample = pd.DataFrame({"agg_id": [0], "loss_id": [3], "sample": ["s0"], "aal": [1.0]})
    stats = pd.DataFrame({
        "agg_id": [0],
        "loss_id": [3],
        "mean": [1.0],
        "p05": [1.0],
        "p16": [1.0],
        "p50": [1.0],
        "p84": [1.0],
        "p95": [1.0],
    })
    curves = pd.DataFrame({
        "agg_id": [0],
        "loss_id": [3],
        "sample": ["s0"],
        "return_period": [50.0],
        "poe": [0.01],
        "loss": [10.0],
    })
    curve_stats = stats.assign(return_period=50.0, poe=0.01)

    write_csv_outputs(tmp_path, sample, stats, curves, curve_stats)

    assert (tmp_path / "tsunami_aal_sample.csv").exists()
    assert (tmp_path / "tsunami_aggcurves_sample.csv").exists()
    assert (tmp_path / "tsunami_aal_stats.csv").exists()
    assert (tmp_path / "tsunami_aggcurves_stats.csv").exists()
    assert not (tmp_path / "tsunami_aal.csv").exists()
    assert not (tmp_path / "tsunami_aggcurves.csv").exists()


def test_infer_total_exposure_value_from_agg_values():
    agg_values = np.array(
        [(100.0, 5.0), (200.0, 6.0), (300.0, 11.0)],
        dtype=[("structural", "f8"), ("number", "f8")],
    )

    assert infer_total_exposure_value({"agg_values": agg_values}) == pytest.approx(300.0)


def test_exposure_value_from_nrml_per_asset_csv(tmp_path):
    csv = tmp_path / "assets.csv"
    csv.write_text(
        "asset_id,number,structural_value_jpy\n"
        "a1,2,100\n"
        "a2,1,50\n"
    )
    xml = tmp_path / "exposure.xml"
    xml.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<nrml xmlns="http://openquake.org/xmlns/nrml/0.5">
  <exposureModel category="buildings" id="test">
    <conversions>
      <costTypes>
        <costType name="structural" type="per_asset" unit="JPY" />
      </costTypes>
    </conversions>
    <exposureFields>
      <field oq="id" input="asset_id" />
      <field oq="number" input="number" />
      <field oq="structural" input="structural_value_jpy" />
    </exposureFields>
    <assets>assets.csv</assets>
  </exposureModel>
</nrml>
"""
    )

    assert exposure_value_from_nrml(xml) == pytest.approx(250.0)


def test_infer_total_exposure_value_prefers_full_exposure_csv(tmp_path):
    csv = tmp_path / "assets.csv"
    csv.write_text(
        "asset_id,number,structural_value_jpy\n"
        "a1,1,100\n"
        "a2,1,200\n"
    )
    xml = tmp_path / "exposure.xml"
    xml.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<nrml xmlns="http://openquake.org/xmlns/nrml/0.5">
  <exposureModel category="buildings" id="test">
    <conversions>
      <costTypes>
        <costType name="structural" type="per_asset" unit="JPY" />
      </costTypes>
    </conversions>
    <exposureFields>
      <field oq="id" input="asset_id" />
      <field oq="number" input="number" />
      <field oq="structural" input="structural_value_jpy" />
    </exposureFields>
    <assets>assets.csv</assets>
  </exposureModel>
</nrml>
"""
    )
    oq = type("Oq", (), {"base_path": str(tmp_path), "inputs": {"exposure": [str(xml)]}})()
    agg_values = np.array(
        [(10.0,), (20.0,)],
        dtype=[("structural", "f8")],
    )

    assert infer_total_exposure_value(
        {"oqparam": oq, "agg_values": agg_values}) == pytest.approx(300.0)


def test_plot_outputs_write_loss_ratio_variants(tmp_path):
    aal_stats = pd.DataFrame({
        "agg_id": [0],
        "loss_id": [3],
        "mean": [1.0e6],
        "p05": [5.0e5],
        "p16": [7.5e5],
        "p50": [1.0e6],
        "p84": [1.25e6],
        "p95": [2.0e6],
    })
    curve_stats = pd.DataFrame({
        "agg_id": [0, 0, 0],
        "loss_id": [3, 3, 3],
        "return_period": [10.0, 100.0, 1000.0],
        "poe": [0.095, 0.01, 0.001],
        "mean": [0.0, 1.0e6, 1.0e9],
        "p05": [0.0, 1.0e5, 1.0e8],
        "p16": [0.0, 5.0e5, 5.0e8],
        "p50": [0.0, 1.0e6, 1.0e9],
        "p84": [1.0e4, 2.0e6, 2.0e9],
        "p95": [1.0e5, 1.0e7, 1.0e10],
    })

    plot_outputs(
        tmp_path,
        aal_stats,
        curve_stats,
        loss_ratio_denominator=1.0e10,
    )

    assert (tmp_path / "tsunami_aal_by_aggregation.png").exists()
    assert (tmp_path / "tsunami_ep_loss_by_return_period.png").exists()
    assert (tmp_path / "tsunami_aal_loss_ratio_by_aggregation.png").exists()
    assert (tmp_path / "tsunami_ep_loss_ratio_by_return_period.png").exists()


def test_portfolio_metrics_sum_aggregate_losses_by_event():
    risk_by_event = pd.DataFrame({
        "event_id": [0, 0, 1, 1],
        "agg_id": [10, 20, 10, 20],
        "loss_id": [3, 3, 3, 3],
        "loss": [100.0, 200.0, 50.0, 70.0],
    })
    ratesm = type("Rates", (), {
        "eids": np.array([0, 1]),
        "samples": ["s0"],
        "rates": np.array([[0.01], [0.02]]),
    })()

    (_aals, _aal_stats, _curves, _curve_stats,
     portfolio_aals, portfolio_aal_stats,
     portfolio_curves, _portfolio_curve_stats) = compute_tsunami_metrics(
         risk_by_event, ratesm, [50], 1.0)

    # Portfolio losses are event totals: eid 0 -> 300, eid 1 -> 120.
    assert portfolio_aals.loc[0, "aal"] == pytest.approx(5.4)
    assert portfolio_aal_stats.loc[0, "mean"] == pytest.approx(5.4)
    assert portfolio_curves.loc[0, "loss"] == pytest.approx(210.0)


def test_portfolio_metrics_use_native_oq_portfolio_agg_id():
    risk_by_event = pd.DataFrame({
        "event_id": [0, 0, 1, 1],
        "agg_id": [0, 2, 0, 2],
        "loss_id": [3, 3, 3, 3],
        "loss": [100.0, 300.0, 50.0, 120.0],
    })
    ratesm = type("Rates", (), {
        "eids": np.array([0, 1]),
        "samples": ["s0"],
        "rates": np.array([[0.01], [0.02]]),
    })()

    (aals, _aal_stats, _curves, _curve_stats,
     portfolio_aals, portfolio_aal_stats,
     _portfolio_curves, _portfolio_curve_stats) = compute_tsunami_metrics(
         risk_by_event, ratesm, [50], 1.0, portfolio_agg_id=2)

    assert aals["agg_id"].tolist() == [0]
    assert aals.loc[0, "aal"] == pytest.approx(2.0)
    assert portfolio_aals.loc[0, "agg_id"] == 2
    assert portfolio_aals.loc[0, "aal"] == pytest.approx(5.4)
    assert portfolio_aal_stats.loc[0, "mean"] == pytest.approx(5.4)


def test_ep_loss_from_rates_handles_sparse_targets():
    losses = np.array([100.0, 50.0])
    rates = np.array([0.01, 0.02])
    # RP 5 target rate is above total rate, so no loss is exceeded often enough.
    # RP 100 target rate equals the largest-loss event annual rate.
    out = ep_loss_from_rates(losses, rates, [5, 100])
    assert out.tolist() == [0.0, 100.0]
