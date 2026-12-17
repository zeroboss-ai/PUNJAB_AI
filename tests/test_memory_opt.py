from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from unittest.mock import patch

import pandas as pd

from terminal.brokers.angelone import AngelOneCatalog, _iter_json_array
from terminal.clock import IST
from terminal.market.catalog import Catalog, KotakCatalog
from terminal.market.chain import ChainService, Leg, RawChain
from terminal.market.hub import QuoteHub
from terminal.market.models import Instrument, Quote


def test_models_use_slots():
    inst = Instrument("nse_cm|1", "nse_cm", "1", "RELIANCE-EQ", "RELIANCE", "EQ")
    q = Quote("nse_cm|1", 100.0)
    assert not hasattr(inst, "__dict__")
    assert not hasattr(q, "__dict__")


def test_iter_json_array_handles_small_chunks(tmp_path):
    p = tmp_path / "arr.json"
    items = [{"token": str(i), "symbol": f"SYM{i}"} for i in range(25)]
    p.write_text(json.dumps(items), encoding="utf-8")
    parsed = list(_iter_json_array(p, chunk_size=37))
    assert parsed == items


def test_angelone_catalog_streaming_sqlite_and_warm_reload(tmp_path):
    future_exp = (datetime.now(IST).date() + timedelta(days=14))
    exp_str = future_exp.strftime("%d%b%Y").upper()
    exp_iso = future_exp.isoformat()

    rows = [
        {
            "token": "35352", "symbol": "NIFTYFUTCE", "name": "NIFTY",
            "expiry": exp_str, "strike": "2400000.0", "lotsize": "65",
            "instrumenttype": "OPTIDX", "exch_seg": "NFO", "tick_size": "5.0",
        },
        {
            "token": "35353", "symbol": "NIFTYFUTPE", "name": "NIFTY",
            "expiry": exp_str, "strike": "2400000.0", "lotsize": "65",
            "instrumenttype": "OPTIDX", "exch_seg": "NFO", "tick_size": "5.0",
        },
        {
            "token": "556625", "symbol": "GOLDM26DECFUT", "name": "GOLDM",
            "expiry": exp_str, "strike": "0.0", "lotsize": "100",
            "instrumenttype": "FUTCOM", "exch_seg": "MCX", "tick_size": "100.0",
        },
        {
            "token": "999999", "symbol": "IGNORECDS", "name": "USDINR",
            "expiry": exp_str, "strike": "8500.0", "lotsize": "1",
            "instrumenttype": "OPTCUR", "exch_seg": "CDS", "tick_size": "25.0",
        },
    ]

    cat = AngelOneCatalog(data_dir=tmp_path)
    cat.master_path.write_text(json.dumps(rows), encoding="utf-8")
    cat._load_master()

    assert cat.status == "ready"
    assert cat.db_path.exists()
    assert cat.get("nse_fo|999999") is None
    assert cat.get("nse_cm|999999") is None
    ce = cat.get("nse_fo|35352")
    assert ce is not None and ce.symbol == "NIFTYFUTCE" and ce.lot == 65
    assert exp_iso in cat.expiries_for("NIFTY")
    assert len(cat.options_for("NIFTY", exp_iso)) == 2
    assert cat.lot_for("NIFTY", exp_iso) == 65
    assert cat.mcx_future("GOLDM") is not None
    assert any(i.key == "nse_fo|35352" for i in cat.search("NIFTYFUTCE"))
    cat.close()

    # Delete JSON to guarantee warm load reads strictly from SQLite
    cat.master_path.unlink()
    cat2 = AngelOneCatalog(data_dir=tmp_path)
    cat2._load_master()
    assert cat2.status == "ready"
    assert exp_iso in cat2.expiries_for("NIFTY")
    assert len(cat2.options_for("NIFTY", exp_iso)) == 2
    assert cat2.mcx_future("GOLDM") is not None
    assert cat2.get("nse_fo|35353") is not None
    cat2.close()


def test_catalog_register_caps_non_index_entries():
    cat = Catalog()
    idx = Instrument("nse_cm|Nifty 50", "nse_cm", "Nifty 50", "NIFTY 50", "NIFTY", "INDEX")
    cat.register(idx)
    extra = [Instrument(f"nse_fo|{i}", "nse_fo", str(i), f"SYM{i}", "NIFTY", "CE") for i in range(Catalog.MAX_CACHED + 50)]
    cat.register(*extra)
    assert len(cat._reg) <= Catalog.MAX_CACHED
    assert cat.get("nse_cm|Nifty 50") is idx


def test_kotak_catalog_refreshes_frame_on_date_rollover():
    loads = []

    class Ins:
        def _load(self, seg):
            loads.append(seg)
            return pd.DataFrame({"psymbol": [1], "ptrdsymbol": ["A"], "psymbolname": ["A"]})

    cat = KotakCatalog(Ins())
    d1 = datetime(2026, 12, 17, 10, 0, tzinfo=IST)
    d2 = datetime(2026, 12, 18, 10, 0, tzinfo=IST)
    with patch("terminal.market.catalog.now_ist", return_value=d1):
        cat._df("nse_fo")
        cat._df("nse_fo")
    assert len(loads) == 1
    with patch("terminal.market.catalog.now_ist", return_value=d2):
        cat._df("nse_fo")
    assert len(loads) == 2


def test_chain_raw_cache_is_bounded():
    class FakeProv:
        source = "sample"

        def __init__(self):
            self.n = 0

        def fetch(self, und, exp):
            self.n += 1
            return RawChain(und, exp, 1, None, 100.0, None, {100.0: {"CE": Leg("nse_fo|1", "C", 1.0, 1.0, 1, 1)}}, fetched=float(self.n))

    svc = ChainService(QuoteHub(), ttl=9999)
    svc.set_provider(FakeProv())
    base = datetime.now(IST).date()
    for i in range(16):
        exp = (base + timedelta(days=i + 1)).isoformat()
        svc._raw_chain("NIFTY", exp)
    assert len(svc._raw) <= 12


def test_quotehub_prunes_unowned_quotes_past_limit():
    hub = QuoteHub()
    hub.want("ui", ["nse_fo|0"])
    for i in range(2005):
        hub.update(Quote(f"nse_fo|{i}", float(i + 1)))
    assert len(hub._q) < 2000
    assert hub.get("nse_fo|0") is not None
    assert hub.get("nse_fo|1") is None
