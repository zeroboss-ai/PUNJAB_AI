"""
Instrument catalog: search by name / "NIFTY 25000 CE" / "RELIANCE", and resolve a key back to an Instrument.
The server always resolves the trading symbol and lot size from HERE - never from what the browser sends.
"""
from __future__ import annotations

import logging
import re
import threading
from datetime import date
from typing import Any

from ..brokers.kotak import _f, parse_expiry
from ..clock import now_ist
from ..models import trim_memory
from . import commodity as cm
from .models import Instrument

log = logging.getLogger("catalog")

CASH = ("nse_cm", "bse_cm")
DERIV = ("nse_fo", "bse_fo", "mcx_fo")
MCX = cm.SEGMENT


class Catalog:
    """Base class: registered instruments (indices etc.) + whatever a subclass can load."""

    def __init__(self) -> None:
        self._reg: dict[str, Instrument] = {}
        self._lock = threading.Lock()
        self.status = "ready"

    MAX_CACHED = 2000

    def register(self, *insts: Instrument) -> None:
        with self._lock:
            for i in insts:
                self._reg[i.key] = i
            if len(self._reg) > self.MAX_CACHED:
                for k in list(self._reg):
                    if len(self._reg) <= self.MAX_CACHED:
                        break
                    if self._reg[k].kind != "INDEX":
                        del self._reg[k]

    def get(self, key: str) -> Instrument | None:
        with self._lock:
            hit = self._reg.get(key)
        if hit:
            return hit
        found = self._lookup(key)
        if found:
            self.register(found)                     # cache it: order/position pages look the same keys up repeatedly
        return found

    def _lookup(self, key: str) -> Instrument | None:            # subclasses
        return None

    def mcx_future(self, name: str, on_or_after: date | None = None) -> Instrument | None:   # subclasses with commodities
        return None

    def mcx_loaded(self) -> bool:
        return False

    def _search_loaded(self, toks: list[str], limit: int) -> list[Instrument]:   # subclasses
        return []

    def search(self, q: str, limit: int = 25) -> list[Instrument]:
        toks = [t for t in re.split(r"[\s,]+", q.strip().upper()) if t]
        if not toks:
            return []
        out: list[Instrument] = []
        with self._lock:
            regs = list(self._reg.values())
        word = toks[0]
        for i in regs:                                            # indices and other registered items
            hay = f"{i.name} {i.symbol}".upper()
            if all(t in hay for t in toks) and i.kind == "INDEX":
                out.append(i)
        out.extend(self._search_loaded(toks, limit))
        seen, uniq = set(), []
        for i in out:
            if i.key not in seen:
                seen.add(i.key)
                uniq.append(i)
        uniq.sort(key=lambda i: (0 if i.name == word else 1, 0 if i.kind in ("INDEX", "EQ") else 1,
                                 i.expiry or date.max, i.strike or 0, i.kind, i.name))
        return uniq[:limit]


# ----------------------------------------------------------------------------------- Kotak
def _kind_from_row(opt: str) -> str:
    o = str(opt or "").strip().upper()
    return o if o in ("CE", "PE") else "FUT"          # NSE/BSE futures carry "XX"; every MCX row that is not CE/PE is read as a future


class KotakCatalog(Catalog):
    """Reads Kotak's daily scrip-master CSVs into SQLite (zero DataFrames in RAM), with DataFrame fallback for mocks."""

    def __init__(self, instruments) -> None:           # KotakInstruments
        super().__init__()
        self.ins = instruments
        self._frames: dict[str, Any] = {}
        self._frame_dates: dict[str, date] = {}
        self._loading: set[str] = set()
        self._fo_date: date | None = None
        self._mcx_date: date | None = None

    @property
    def _use_sql(self) -> bool:
        return hasattr(self.ins, "ensure_segment") and hasattr(self.ins, "query_sql")

    def close(self) -> None:
        fn = getattr(self.ins, "close", None)
        if callable(fn):
            fn()

    def warm(self, segments=None) -> None:
        pass

    @staticmethod
    def _sql_row_to_inst(r: tuple) -> Instrument:
        key, seg, tok, sym, name, kind, lot, tick, exp_iso, strike, desc = r
        exp = date.fromisoformat(exp_iso) if exp_iso else None
        if seg == MCX and not desc:
            desc = cm.label_of(name)
        return Instrument(key, seg, tok, sym, name, kind, lot=int(lot), tick=float(tick), expiry=exp, strike=strike, desc=desc)

    def _df(self, seg: str):
        today = now_ist().date()
        df = self._frames.get(seg)
        if df is None or self._frame_dates.get(seg) != today:
            if seg in self._frames:
                del self._frames[seg]
                self._fo_cache = None
                self._mcx_cache = None
                trim_memory()
            df = self.ins._load(seg)
            self._frames[seg] = df
            self._frame_dates[seg] = today
        return df

    def _col(self, df, *names):
        for n in names:
            if n in df.columns:
                return n
        return None

    def _row_to_inst(self, seg: str, r, c: dict) -> Instrument | None:
        try:
            tok_col = c.get("tok")
            if not tok_col:
                return None
            tok_val = _f(r.get(tok_col))
            if tok_val <= 0:
                return None
            token = str(int(tok_val))
            tick = max(_f(r.get(c.get("tick"))) / 100.0, 0.01) if c.get("tick") else 0.05
            lot = max(int(_f(r.get(c.get("lot")), 1)), 1) if c.get("lot") else 1
            if seg in CASH:
                return Instrument(f"{seg}|{token}", seg, token, str(r.get(c.get("trd")) or "").strip(), str(r.get(c.get("name")) or "").strip(), "EQ",
                                  lot=1, tick=tick, desc=str(r.get(c.get("desc")) or "") if c.get("desc") else "")
            kind = _kind_from_row(r.get(c.get("opt")))
            exp = parse_expiry(r.get(c.get("exp")), now_ist().date(), seg) if c.get("exp") else None
            strike = _f(r.get(c.get("strike"))) / 100.0 if kind in ("CE", "PE") and c.get("strike") else None
            name = str(r.get(c.get("name")) or "").strip()
            desc = cm.label_of(name) if seg == MCX else ""
            return Instrument(f"{seg}|{token}", seg, token, str(r.get(c.get("trd")) or "").strip(), name, kind,
                              lot=lot, tick=tick, expiry=exp, strike=strike, desc=desc)
        except Exception:
            return None

    def _cols(self, df) -> dict:
        return {"tok": self._col(df, "psymbol"), "trd": self._col(df, "ptrdsymbol"), "name": self._col(df, "psymbolname"),
                "opt": self._col(df, "poptiontype"), "exp": self._col(df, "pexpirydate", "lexpirydate"),
                "strike": self._col(df, "dstrikeprice"), "lot": self._col(df, "llotsize", "ilotsize"),
                "tick": self._col(df, "dticksize"), "desc": self._col(df, "pdesc"), "grp": self._col(df, "pgroup")}

    def fo_names(self) -> dict[str, int]:
        """Every NSE underlying that has listed options (index or stock) -> its lot size. Read once from the F&O scrip master."""
        today = now_ist().date()
        hit = getattr(self, "_fo_cache", None)
        if hit is not None and self._fo_date == today:
            return hit
        if self._use_sql:
            self.ins.ensure_segment("nse_fo")
            rows = self.ins.query_sql(
                "SELECT UPPER(TRIM(name)), MAX(lot) FROM instruments "
                "WHERE segment = 'nse_fo' AND kind IN ('CE', 'PE') AND TRIM(name) != '' "
                "GROUP BY UPPER(TRIM(name))"
            )
            out = {n: max(int(l or 1), 1) for n, l in rows if n}
            self._fo_cache, self._fo_date = out, today
            return out
        df = self._df("nse_fo")
        c = self._cols(df)
        opt = df[c["opt"]].astype(str).str.upper()
        sub = df[opt.isin(["CE", "PE"])]
        names = sub[c["name"]].astype(str).str.strip().str.upper()
        lots = sub[c["lot"]] if c["lot"] else None
        out: dict[str, int] = {}
        for i, n in enumerate(names):
            if n and n not in out:
                out[n] = max(int(_f(lots.iloc[i], 1)), 1) if lots is not None else 1
        self._fo_cache, self._fo_date = out, today
        return out

    def fo_underlyings(self, q: str, limit: int = 12) -> list[dict]:
        """F&O underlyings whose name starts with q, then those whose company name contains it. [{name, label, lot}]"""
        q = q.strip().upper()
        names = self.fo_names()
        desc: dict[str, str] = {}
        if self._use_sql:
            if self.ins.segment_loaded("nse_cm"):
                rows = self.ins.query_sql(
                    "SELECT UPPER(TRIM(name)), desc FROM instruments "
                    "WHERE segment = 'nse_cm' AND desc != '' AND (grp = '' OR grp IN ('EQ', 'BE'))"
                )
                for n, d in rows:
                    if n in names and n not in desc:
                        desc[n] = d.strip()
        else:
            cm_df = self._frames.get("nse_cm")                              # company names, only if the cash list is already loaded
            if cm_df is not None:
                c = self._cols(cm_df)
                if c["name"] and c["desc"]:
                    grp = cm_df[c["grp"]].astype(str) if c["grp"] else None
                    sub = cm_df if grp is None else cm_df[grp.isin(["EQ", "BE"])]
                    nm = sub[c["name"]].astype(str).str.strip().str.upper()
                    for n, d in zip(nm, sub[c["desc"]].astype(str)):
                        if n in names and n not in desc:
                            desc[n] = d.strip()
        first = sorted(n for n in names if n.startswith(q))
        second = sorted(n for n in names if n not in first and q in desc.get(n, "").upper()) if len(q) >= 3 else []
        return [{"name": n, "label": desc.get(n, n), "lot": names[n]} for n in (first + second)[:limit]]

    def _lookup(self, key: str) -> Instrument | None:
        if "|" not in key:
            return None
        seg, token = key.split("|", 1)
        if seg not in CASH + DERIV or not token.isdigit():
            return None
        if self._use_sql:
            try:
                self.ins.ensure_segment(seg)
                rows = self.ins.query_sql(
                    "SELECT key, segment, token, symbol, name, kind, lot, tick, expiry, strike, desc "
                    "FROM instruments WHERE key = ?",
                    (f"{seg}|{int(token)}",),
                )
                return self._sql_row_to_inst(rows[0]) if rows else None
            except Exception:
                return None
        try:
            df = self._df(seg)
        except Exception:
            return None
        c = self._cols(df)
        hit = df[df[c["tok"]] == int(token)]
        return None if hit.empty else self._row_to_inst(seg, hit.iloc[0], c)

    def _search_loaded(self, toks: list[str], limit: int) -> list[Instrument]:
        want_opt = next((t for t in toks if t in ("CE", "PE", "FUT")), None)
        nums = [t for t in toks if re.fullmatch(r"\d+(\.\d+)?", t)]
        words = [t for t in toks if t not in ("CE", "PE", "FUT") and t not in nums]
        if not words:
            return []
        name, extra = words[0], words[1:]
        out: list[Instrument] = []
        out.extend(self._search_mcx(words, want_opt, nums))
        if out and not (want_opt or nums):
            return out[: limit * 4]
        if name in ("SENSEX", "BANKEX"):
            segs = ("bse_fo",)
        elif want_opt or nums:
            segs = ("nse_fo", "bse_fo")
        else:
            segs = CASH
        if self._use_sql:
            today_iso = now_ist().date().isoformat()
            for seg in segs:
                if not self.ins.segment_loaded(seg) and seg in ("nse_fo", "bse_fo") and not (want_opt or nums) and len(name) < 3:
                    continue
                try:
                    self.ins.ensure_segment(seg)
                except Exception as e:
                    log.warning("search: %s unavailable: %r", seg, e)
                    continue
                clauses = ["segment = ?"]
                params: list[Any] = [seg]
                if seg in CASH:
                    clauses.append("(UPPER(name) LIKE ? OR UPPER(desc) LIKE ?)")
                    params.extend([f"{name}%", f"%{name}%"])
                    if seg == "nse_cm":
                        clauses.append("(grp = '' OR grp IN ('EQ', 'BE', 'SM', 'ST', 'BZ', 'IV'))")
                else:
                    clauses.append("UPPER(name) LIKE ?")
                    params.append(f"{name}%")
                    if want_opt:
                        clauses.append("kind = ?")
                        params.append(want_opt)
                    else:
                        clauses.append("kind IN ('CE', 'PE', 'FUT')")
                    if nums:
                        ph = ",".join("?" for _ in nums)
                        clauses.append(f"strike IN ({ph})")
                        params.extend(float(n) for n in nums)
                    clauses.append("(expiry IS NULL OR expiry >= ?)")
                    params.append(today_iso)
                for t in extra:
                    clauses.append("UPPER(symbol) LIKE ?")
                    params.append(f"%{t}%")
                sql = (
                    "SELECT key, segment, token, symbol, name, kind, lot, tick, expiry, strike, desc "
                    f"FROM instruments WHERE {' AND '.join(clauses)} "
                    "ORDER BY COALESCE(expiry, '9999-12-31'), COALESCE(strike, 0), kind "
                    "LIMIT ?"
                )
                params.append(4000 if seg in DERIV else 60)
                rows = self.ins.query_sql(sql, params)
                insts = [self._sql_row_to_inst(r) for r in rows]
                if seg in DERIV and insts:
                    exps = sorted({i.expiry for i in insts if i.expiry})[:3]
                    out.extend(i for i in insts if i.expiry in exps or i.expiry is None)
                else:
                    out.extend(insts)
            return out[: limit * 4]
        for seg in segs:
            if seg not in self._frames and seg in ("nse_fo", "bse_fo") and not (want_opt or nums) and len(name) < 3:
                continue                                        # don't download huge F&O files for a 1-2 letter search
            try:
                df = self._df(seg)
            except Exception as e:
                log.warning("search: %s unavailable: %r", seg, e)
                continue
            c = self._cols(df)
            names = df[c["name"]].astype(str).str.upper()
            m = names.str.startswith(name)
            if seg in CASH and c["desc"]:
                m |= df[c["desc"]].astype(str).str.upper().str.contains(re.escape(name), na=False)
            if seg in DERIV:
                opt = df[c["opt"]].astype(str).str.upper()
                m &= opt.isin(["CE", "PE", "XX"])
                if want_opt:
                    m &= opt.eq("XX" if want_opt == "FUT" else want_opt)
                if nums and c.get("strike"):
                    import pandas as pd
                    strikes = pd.to_numeric(df[c["strike"]], errors="coerce").fillna(0.0) / 100.0
                    sm = False
                    for n in nums:
                        try:
                            sm = sm | strikes.eq(float(n))
                        except Exception:
                            pass
                    m &= sm
            for t in extra:
                m &= df[c["trd"]].astype(str).str.upper().str.contains(re.escape(t), na=False)
            sub = df[m]
            if seg in DERIV and not sub.empty:
                insts = [inst for _, r in sub.head(4000).iterrows() if (inst := self._row_to_inst(seg, r, c)) is not None]
                today = now_ist().date()
                insts = [i for i in insts if i.expiry is None or i.expiry >= today]
                exps = sorted({i.expiry for i in insts if i.expiry})[:3]        # nearest three expiries only
                out.extend(i for i in insts if i.expiry in exps or i.expiry is None)
            else:
                if c.get("grp") and seg == "nse_cm":
                    sub = sub[sub[c["grp"]].astype(str).isin(["EQ", "BE", "SM", "ST", "BZ", "IV"])]
                for _, r in sub.head(60).iterrows():
                    inst = self._row_to_inst(seg, r, c)
                    if inst is not None:
                        out.append(inst)
        return out[: limit * 4]


    # ------------------------------------------------------------------------ commodities (MCX)
    def _mcx_df(self):
        try:
            return self._df(MCX)
        except Exception as e:
            log.warning("MCX scrip master unavailable: %r", e)
            return None

    def _mcx_names_in(self, df, c) -> set[str]:
        return set(df[c["name"]].astype(str).str.strip().str.upper())

    def _search_mcx(self, words: list[str], want_opt: str | None, nums: list[str]) -> list[Instrument]:
        """Commodity search: 'gold', 'gold mini', 'crude', 'naturalgas', 'silver 150000 ce'. Futures only unless CE/PE or a strike is typed."""
        if not words:
            return []
        hit = cm.resolve(words)
        if self._use_sql:
            mcx_ready = self.ins.segment_loaded(MCX)
            if not hit and not mcx_ready and len(words[0]) < 3:
                return []
            if not (hit or mcx_ready or len(words[0]) >= 3):
                return []
            try:
                self.ins.ensure_segment(MCX)
            except Exception as e:
                log.warning("MCX scrip master unavailable: %r", e)
                return []
            today_iso = now_ist().date().isoformat()
            clauses = ["segment = ?", "(expiry IS NULL OR expiry >= ?)"]
            params: list[Any] = [MCX, today_iso]
            if hit:
                ph = ",".join("?" for _ in hit)
                clauses.append(f"UPPER(TRIM(name)) IN ({ph})")
                params.extend(hit)
            else:
                clauses.append("UPPER(TRIM(name)) LIKE ?")
                params.append(f"{words[0]}%")
                for t in words[1:]:
                    clauses.append("UPPER(symbol) LIKE ?")
                    params.append(f"%{t}%")
            if want_opt in ("CE", "PE"):
                clauses.append("kind = ?")
                params.append(want_opt)
            elif nums:
                clauses.append("kind IN ('CE', 'PE')")
            else:
                clauses.append("kind = 'FUT'")
            if nums:
                ph = ",".join("?" for _ in nums)
                clauses.append(f"strike IN ({ph})")
                params.extend(float(n) for n in nums)
            sql = (
                "SELECT key, segment, token, symbol, name, kind, lot, tick, expiry, strike, desc "
                f"FROM instruments WHERE {' AND '.join(clauses)} "
                "ORDER BY COALESCE(expiry, '9999-12-31'), COALESCE(strike, 0), kind LIMIT 4000"
            )
            insts = [self._sql_row_to_inst(r) for r in self.ins.query_sql(sql, params)]
            if want_opt in ("CE", "PE") or nums:
                exps = sorted({i.expiry for i in insts if i.expiry})[:3]
                insts = [i for i in insts if i.expiry in exps or i.expiry is None]
            return insts
        if not hit and (MCX not in self._frames and len(words[0]) < 3):
            return []
        df = self._mcx_df() if (hit or MCX in self._frames or len(words[0]) >= 3) else None
        if df is None or df.empty:
            return []
        c = self._cols(df)
        names = df[c["name"]].astype(str).str.strip().str.upper()
        if hit:
            m = names.isin(hit)
        else:                                                     # a name the table does not know: still searchable
            m = names.str.startswith(words[0])
            for t in words[1:]:
                m &= df[c["trd"]].astype(str).str.upper().str.contains(re.escape(t), na=False)
        opt = df[c["opt"]].astype(str).str.strip().str.upper()
        is_opt = opt.isin(["CE", "PE"])
        if want_opt in ("CE", "PE"):
            m &= opt.eq(want_opt)
        elif nums:
            m &= is_opt
        elif want_opt == "FUT":
            m &= ~is_opt
        else:
            m &= ~is_opt                                          # plain name: the futures; options come with CE / PE / a strike
        if nums and c.get("strike"):
            import pandas as pd
            strikes = pd.to_numeric(df[c["strike"]], errors="coerce").fillna(0.0) / 100.0
            sm = False
            for n in nums:
                try:
                    sm = sm | strikes.eq(float(n))
                except Exception:
                    pass
            m &= sm
        sub = df[m]
        if sub.empty:
            return []
        today = now_ist().date()
        insts = [inst for _, r in sub.head(4000).iterrows() if (inst := self._row_to_inst(MCX, r, c)) is not None]
        insts = [i for i in insts if i.expiry is None or i.expiry >= today]
        if want_opt in ("CE", "PE") or nums:
            exps = sorted({i.expiry for i in insts if i.expiry})[:3]
            insts = [i for i in insts if i.expiry in exps or i.expiry is None]
        return insts

    def mcx_names(self) -> dict[str, dict]:
        """Every MCX underlying that has OPTIONS in Kotak's file -> {lot, label, group, size}. Read once."""
        today = now_ist().date()
        hit = getattr(self, "_mcx_cache", None)
        if hit is not None and self._mcx_date == today:
            return hit
        if self._use_sql:
            self.ins.ensure_segment(MCX)
            rows = self.ins.query_sql(
                "SELECT UPPER(TRIM(name)), MAX(lot) FROM instruments "
                "WHERE segment = ? AND kind IN ('CE', 'PE') AND TRIM(name) != '' "
                "GROUP BY UPPER(TRIM(name))",
                (MCX,),
            )
            out = {n: {"lot": max(int(l or 1), 1), **cm.info(n)} for n, l in rows if n}
            self._mcx_cache, self._mcx_date = out, today
            return out
        df = self._df(MCX)
        c = self._cols(df)
        opt = df[c["opt"]].astype(str).str.strip().str.upper()
        sub = df[opt.isin(["CE", "PE"])]
        out: dict[str, dict] = {}
        lots = sub[c["lot"]] if c["lot"] else None
        for i, n in enumerate(sub[c["name"]].astype(str).str.strip().str.upper()):
            if n and n not in out:
                out[n] = {"lot": max(int(_f(lots.iloc[i], 1)), 1) if lots is not None else 1, **cm.info(n)}
        self._mcx_cache, self._mcx_date = out, today
        return out

    def mcx_underlyings(self, q: str, limit: int = 12) -> list[dict]:
        q = q.strip().upper()
        names = self.mcx_names()
        hit = set(cm.resolve(q.split())) | {n for n in names if n.startswith(q)}
        return [{"name": n, "label": names[n]["label"], "lot": names[n]["lot"], "size": names[n]["size"]}
                for n in sorted(hit) if n in names][:limit]

    def mcx_future(self, name: str, on_or_after: date | None = None) -> Instrument | None:
        """The future an option on `name` is written on: the nearest future that expires on/after the option's expiry
        (ASSUMPTION - MCX options are options on futures; Kotak's file does not say which one). Without a date: the front month."""
        today = now_ist().date()
        cutoff = (on_or_after or today).isoformat()
        if self._use_sql:
            try:
                self.ins.ensure_segment(MCX)
                rows = self.ins.query_sql(
                    "SELECT key, segment, token, symbol, name, kind, lot, tick, expiry, strike, desc "
                    "FROM instruments WHERE segment = ? AND UPPER(TRIM(name)) = ? AND kind = 'FUT' "
                    "AND expiry IS NOT NULL AND expiry >= ? ORDER BY expiry LIMIT 1",
                    (MCX, name.strip().upper(), cutoff),
                )
                return self._sql_row_to_inst(rows[0]) if rows else None
            except Exception as e:
                log.warning("MCX scrip master unavailable: %r", e)
                return None
        df = self._mcx_df()
        if df is None:
            return None
        c = self._cols(df)
        names = df[c["name"]].astype(str).str.strip().str.upper()
        opt = df[c["opt"]].astype(str).str.strip().str.upper()
        sub = df[names.eq(name.upper()) & ~opt.isin(["CE", "PE"])]
        futs = [self._row_to_inst(MCX, r, c) for _, r in sub.head(60).iterrows()]
        futs = sorted((i for i in futs if i.expiry and i.expiry >= (on_or_after or today)), key=lambda i: i.expiry)
        return futs[0] if futs else None

    def mcx_loaded(self) -> bool:
        if self._use_sql:
            return self.ins.segment_loaded(MCX)
        return MCX in self._frames


class LazyCatalog(Catalog):
    """A stable object the rest of the app can hold while the real catalog (sample or Kotak) is created later."""

    def __init__(self) -> None:
        super().__init__()
        self.inner: Catalog | None = None

    def set(self, inner: Catalog | None) -> None:
        prev = self.inner
        self.inner = inner
        if prev is not None and prev is not inner:
            close_fn = getattr(prev, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def _lookup(self, key: str) -> Instrument | None:
        return self.inner.get(key) if self.inner else None

    def search(self, q: str, limit: int = 25) -> list[Instrument]:
        return self.inner.search(q, limit) if self.inner else []

    def mcx_future(self, name: str, on_or_after: date | None = None) -> Instrument | None:
        f = getattr(self.inner, "mcx_future", None)
        return f(name, on_or_after) if f else None

    def mcx_loaded(self) -> bool:
        f = getattr(self.inner, "mcx_loaded", None)
        return bool(f and f())

    @property
    def loading(self) -> bool:
        return getattr(self.inner, "status", "ready") == "loading"
