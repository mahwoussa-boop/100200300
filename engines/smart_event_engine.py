"""
engines/smart_event_engine.py — منظومة الأحداث الذكية v1.0
══════════════════════════════════════════════════════════════
▸ Event Sourcing: كل حدث يُسجَّل بـ SQLite (لا شيء يُفقد)
▸ Price Watch: رصد تلقائي لعودة أسعار المنافسين — يُعيد المنتج للبطاقات
▸ AI Batcher: دُفعات ذكية + Cache محلي = أقل تكلفة / أفضل نتائج
▸ Data Flow Auditor: تتبع كامل من الكشط إلى بطاقة المنتج
▸ Smart Action Router: توجيه تلقائي للمنتجات حسب الحدث
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

_logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════════════
#  Event Types — كل الأحداث الممكنة في المنظومة
# ══════════════════════════════════════════════════════════════════════════
class EventType:
    # أحداث الكشط
    SCRAPE_STARTED     = "scrape_started"
    SCRAPE_COMPLETED   = "scrape_completed"
    PRODUCT_SCRAPED    = "product_scraped"

    # أحداث التحليل
    ANALYSIS_STARTED   = "analysis_started"
    ANALYSIS_COMPLETED = "analysis_completed"
    PRODUCT_MATCHED    = "product_matched"
    PRODUCT_MISSING    = "product_missing"
    PRODUCT_EXCLUDED   = "product_excluded"

    # أحداث المستخدم
    PRICE_SENT_MAKE    = "price_sent_make"
    PRODUCT_APPROVED   = "product_approved"
    PRODUCT_REMOVED    = "product_removed"
    PRODUCT_IGNORED    = "product_ignored"
    SALLA_EXPORTED     = "salla_exported"

    # أحداث النظام الذكي
    PRICE_REACTIVATED  = "price_reactivated"    # عودة من processed بسبب سعر جديد
    PRICE_UPDATED      = "price_updated"         # تغيّر سعر المنافس
    AI_VERIFIED        = "ai_verified"           # AI تحقق من المطابقة
    AI_CORRECTED       = "ai_corrected"          # AI صحّح القسم


@dataclass
class ProductEvent:
    event_type: str
    product_key: str
    product_name: str = ""
    competitor: str = ""
    our_price: float = 0.0
    comp_price: float = 0.0
    section: str = ""
    notes: str = ""
    payload: dict = field(default_factory=dict)
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat()[:19])
    session_id: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["payload"] = json.dumps(d["payload"], ensure_ascii=False)
        return d


# ══════════════════════════════════════════════════════════════════════════
#  SQLite Event Store
# ══════════════════════════════════════════════════════════════════════════
class EventStore:
    """
    قاعدة أحداث مستندة إلى SQLite — تحتفظ بكل حدث وتدعم الاستعلام.
    Thread-safe عبر WAL mode + busy_timeout.
    """
    _lock = threading.Lock()

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        conn = self._conn()
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS product_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp   TEXT NOT NULL,
            event_type  TEXT NOT NULL,
            product_key TEXT NOT NULL,
            product_name TEXT DEFAULT '',
            competitor  TEXT DEFAULT '',
            our_price   REAL DEFAULT 0,
            comp_price  REAL DEFAULT 0,
            section     TEXT DEFAULT '',
            notes       TEXT DEFAULT '',
            payload     TEXT DEFAULT '{}',
            session_id  TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_pe_key   ON product_events(product_key);
        CREATE INDEX IF NOT EXISTS idx_pe_type  ON product_events(event_type);
        CREATE INDEX IF NOT EXISTS idx_pe_ts    ON product_events(timestamp);

        CREATE TABLE IF NOT EXISTS price_watch (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            product_key     TEXT NOT NULL,
            product_name    TEXT NOT NULL,
            competitor      TEXT NOT NULL,
            processed_price REAL NOT NULL,
            current_price   REAL DEFAULT 0,
            threshold_pct   REAL DEFAULT 5.0,
            last_checked    TEXT,
            status          TEXT DEFAULT 'watching',
            UNIQUE(product_key, competitor)
        );

        CREATE TABLE IF NOT EXISTS ai_cache (
            cache_key   TEXT PRIMARY KEY,
            response    TEXT NOT NULL,
            model       TEXT DEFAULT '',
            tokens_used INTEGER DEFAULT 0,
            created_at  TEXT NOT NULL,
            hit_count   INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS data_flow_audit (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id  TEXT NOT NULL,
            stage       TEXT NOT NULL,
            input_count INTEGER DEFAULT 0,
            output_count INTEGER DEFAULT 0,
            lost_count  INTEGER DEFAULT 0,
            details     TEXT DEFAULT '{}',
            timestamp   TEXT DEFAULT (datetime('now','localtime'))
        );
        """)
        conn.commit()
        conn.close()

    def append(self, event: ProductEvent) -> int:
        """يُضيف حدثاً ويُعيد ID المُدرج."""
        with self._lock:
            conn = self._conn()
            try:
                cur = conn.execute(
                    """INSERT INTO product_events
                       (timestamp,event_type,product_key,product_name,competitor,
                        our_price,comp_price,section,notes,payload,session_id)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (event.timestamp, event.event_type, event.product_key,
                     event.product_name, event.competitor, event.our_price,
                     event.comp_price, event.section, event.notes,
                     json.dumps(event.payload, ensure_ascii=False),
                     event.session_id)
                )
                conn.commit()
                return cur.lastrowid
            finally:
                conn.close()

    def get_product_history(self, product_key: str, limit: int = 50) -> List[dict]:
        conn = self._conn()
        rows = conn.execute(
            "SELECT * FROM product_events WHERE product_key=? ORDER BY id DESC LIMIT ?",
            (product_key, limit)
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_recent(self, event_type: str = "", limit: int = 100) -> List[dict]:
        conn = self._conn()
        if event_type:
            rows = conn.execute(
                "SELECT * FROM product_events WHERE event_type=? ORDER BY id DESC LIMIT ?",
                (event_type, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM product_events ORDER BY id DESC LIMIT ?",
                (limit,)
            ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_summary(self) -> dict:
        conn = self._conn()
        total = conn.execute("SELECT COUNT(*) FROM product_events").fetchone()[0]
        by_type = conn.execute(
            "SELECT event_type, COUNT(*) as cnt FROM product_events GROUP BY event_type"
        ).fetchall()
        conn.close()
        return {"total": total, "by_type": {r[0]: r[1] for r in by_type}}


# ══════════════════════════════════════════════════════════════════════════
#  Price Watch Engine — يرصد تغيّر أسعار المنافسين
# ══════════════════════════════════════════════════════════════════════════
class PriceWatchEngine:
    """
    يراقب المنتجات التي تم ترحيلها (send_price) ويُعيدها للبطاقات
    إذا عاد المنافس لسعر أقل من سعرنا الجديد.
    """

    def __init__(self, db_path: str, event_store: EventStore):
        self.db_path = db_path
        self.events  = event_store

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.row_factory = sqlite3.Row
        return conn

    def register_for_watch(
        self,
        product_key: str,
        product_name: str,
        competitor: str,
        processed_price: float,
        threshold_pct: float = 3.0,
    ) -> None:
        """يُسجّل منتجاً للمراقبة بعد ترحيله."""
        conn = self._conn()
        conn.execute(
            """INSERT OR REPLACE INTO price_watch
               (product_key,product_name,competitor,processed_price,threshold_pct,
                last_checked,status)
               VALUES (?,?,?,?,?,?,?)""",
            (product_key, product_name, competitor, processed_price,
             threshold_pct, datetime.now().isoformat()[:19], "watching")
        )
        conn.commit()
        conn.close()

    def check_prices(self, new_comp_data: Dict[str, List[dict]]) -> List[dict]:
        """
        يقارن الأسعار الجديدة مع المنتجات المراقَبة.
        new_comp_data = {competitor_domain: [{"name":..., "price":...}, ...]}

        يُعيد قائمة المنتجات التي يجب إعادة تفعيلها.
        """
        conn = self._conn()
        watched = conn.execute(
            "SELECT * FROM price_watch WHERE status='watching'"
        ).fetchall()
        conn.close()

        reactivated = []

        for w in watched:
            pkey     = w["product_key"]
            pname    = w["product_name"]
            comp     = w["competitor"]
            proc_prc = float(w["processed_price"])
            thresh   = float(w["threshold_pct"])

            # ابحث عن المنتج في البيانات الجديدة
            comp_products = new_comp_data.get(comp, [])
            if not comp_products:
                # جرّب domain بدون www
                for k, v in new_comp_data.items():
                    if comp in k or k in comp:
                        comp_products = v
                        break

            if not comp_products:
                continue

            # بحث fuzzy بسيط عن المنتج
            best_match = self._find_product_in_list(pname, comp_products)
            if not best_match:
                continue

            new_price = float(best_match.get("price", 0) or 0)
            if new_price <= 0:
                continue

            # تحقق: هل الأسعار الجديدة أقل من سعرنا بعد التعديل؟
            # processed_price = السعر الذي تم ترحيل المنتج عليه (سعرنا الجديد)
            drop_pct = (proc_prc - new_price) / proc_prc * 100 if proc_prc > 0 else 0
            if new_price < proc_prc and drop_pct >= thresh:
                reactivated.append({
                    "product_key": pkey,
                    "product_name": pname,
                    "competitor": comp,
                    "old_comp_price": proc_prc,
                    "new_comp_price": new_price,
                    "drop_pct": round(drop_pct, 1),
                    "reason": f"المنافس خفّض سعره من {proc_prc:.0f} إلى {new_price:.0f} ر.س ({drop_pct:.1f}%↓)"
                })

                # سجّل الحدث
                self.events.append(ProductEvent(
                    event_type=EventType.PRICE_REACTIVATED,
                    product_key=pkey,
                    product_name=pname,
                    competitor=comp,
                    our_price=proc_prc,
                    comp_price=new_price,
                    notes=f"إعادة تفعيل: سعر جديد {new_price:.0f} < سعرنا {proc_prc:.0f}",
                ))

                # تحديث حالة المراقبة
                conn = self._conn()
                conn.execute(
                    "UPDATE price_watch SET status='reactivated', current_price=?, last_checked=? WHERE product_key=? AND competitor=?",
                    (new_price, datetime.now().isoformat()[:19], pkey, comp)
                )
                conn.commit()
                conn.close()

        return reactivated

    def _find_product_in_list(self, product_name: str, products: List[dict]) -> Optional[dict]:
        """يجد المنتج في القائمة بمطابقة نصية مرنة."""
        norm = self._norm(product_name)
        # مطابقة مباشرة أولاً
        for p in products:
            pn = self._norm(str(p.get("name") or p.get("product_name") or ""))
            if pn == norm:
                return p
        # مطابقة جزئية
        for p in products:
            pn = self._norm(str(p.get("name") or p.get("product_name") or ""))
            if norm in pn or pn in norm:
                return p
        # fuzzy بسيط
        try:
            from rapidfuzz import process as rf, fuzz
            names = [str(p.get("name") or "") for p in products]
            best = rf.extractOne(product_name, names, scorer=fuzz.token_set_ratio)
            if best and best[1] >= 85:
                return products[names.index(best[0])]
        except ImportError:
            pass
        return None

    @staticmethod
    def _norm(s: str) -> str:
        import unicodedata
        t = unicodedata.normalize("NFKC", str(s or "")).lower()
        t = re.sub(r"[\u064B-\u065F\u0670]", "", t)
        return re.sub(r"\s+", " ", t).strip()

    def get_watched_count(self) -> int:
        conn = self._conn()
        n = conn.execute("SELECT COUNT(*) FROM price_watch WHERE status='watching'").fetchone()[0]
        conn.close()
        return n

    def get_all_watched(self) -> List[dict]:
        conn = self._conn()
        rows = conn.execute("SELECT * FROM price_watch ORDER BY product_name").fetchall()
        conn.close()
        return [dict(r) for r in rows]


# ══════════════════════════════════════════════════════════════════════════
#  AI Smart Batcher — أقل تكلفة + أعلى استفادة
# ══════════════════════════════════════════════════════════════════════════
class AISmartBatcher:
    """
    يُحسّن استخدام الـ AI:
    1. Cache محلي في SQLite — لا يُعاد السؤال عن نفس الشيء
    2. Batch requests — يجمع أسئلة متعددة في طلب واحد
    3. Smart fallback — يستخدم أرخص نموذج ممكن
    4. Token tracking — يتتبع التكلفة
    """

    def __init__(self, db_path: str, cache_ttl_hours: int = 72):
        self.db_path      = db_path
        self.cache_ttl    = cache_ttl_hours
        self._queue: List[dict] = []
        self._lock = threading.Lock()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.row_factory = sqlite3.Row
        return conn

    def _cache_key(self, prompt: str) -> str:
        return hashlib.md5(prompt.encode("utf-8")).hexdigest()

    def _get_cached(self, prompt: str) -> Optional[str]:
        key = self._cache_key(prompt)
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT response, created_at FROM ai_cache WHERE cache_key=?", (key,)
            ).fetchone()
            if not row:
                return None
            # تحقق من انتهاء الصلاحية
            created = datetime.fromisoformat(row["created_at"])
            if datetime.now() - created > timedelta(hours=self.cache_ttl):
                conn.execute("DELETE FROM ai_cache WHERE cache_key=?", (key,))
                conn.commit()
                return None
            # تحديث hit_count
            conn.execute("UPDATE ai_cache SET hit_count=hit_count+1 WHERE cache_key=?", (key,))
            conn.commit()
            return row["response"]
        finally:
            conn.close()

    def _save_cache(self, prompt: str, response: str, model: str = "", tokens: int = 0) -> None:
        key = self._cache_key(prompt)
        conn = self._conn()
        conn.execute(
            """INSERT OR REPLACE INTO ai_cache
               (cache_key,response,model,tokens_used,created_at,hit_count)
               VALUES (?,?,?,?,?,0)""",
            (key, response, model, tokens, datetime.now().isoformat()[:19])
        )
        conn.commit()
        conn.close()

    def verify_match_batch(self, pairs: List[Tuple[str, str]]) -> List[dict]:
        """
        يتحقق من مطابقة عدة أزواج منتجات في طلب AI واحد.
        pairs = [(our_product, comp_product), ...]
        يُعيد قائمة نتائج بنفس الترتيب.
        """
        if not pairs:
            return []

        results = [None] * len(pairs)
        uncached_indices = []
        uncached_pairs = []

        # تحقق من الـ Cache أولاً
        for i, (our, comp) in enumerate(pairs):
            prompt = f"MATCH:{our.strip().lower()}|{comp.strip().lower()}"
            cached = self._get_cached(prompt)
            if cached:
                try:
                    results[i] = json.loads(cached)
                except Exception:
                    results[i] = {"match": True, "confidence": 85, "reason": cached}
            else:
                uncached_indices.append(i)
                uncached_pairs.append((our, comp))

        if not uncached_pairs:
            return results  # type: ignore[return-value]

        # بناء Batch prompt
        batch_prompt = self._build_batch_match_prompt(uncached_pairs)

        try:
            ai_response = self._call_ai(batch_prompt)
            batch_results = self._parse_batch_match_response(ai_response, len(uncached_pairs))

            for list_idx, orig_idx in enumerate(uncached_indices):
                res = batch_results[list_idx] if list_idx < len(batch_results) else {
                    "match": True, "confidence": 70, "reason": "لم يُعالَج"
                }
                results[orig_idx] = res
                # Cache
                our, comp = uncached_pairs[list_idx]
                key_str = f"MATCH:{our.strip().lower()}|{comp.strip().lower()}"
                self._save_cache(key_str, json.dumps(res, ensure_ascii=False))

        except Exception as e:
            _logger.error("AI batch verify error: %s", e)
            for i in uncached_indices:
                results[i] = {"match": True, "confidence": 70, "reason": f"خطأ AI: {str(e)[:50]}"}

        return results  # type: ignore[return-value]

    def categorize_missing_batch(self, products: List[dict]) -> List[dict]:
        """
        يُصنّف دُفعة من المنتجات المفقودة (الجنس + التصنيف + الأولوية).
        يُعيد نفس القائمة مع إضافة حقول: gender, category, priority
        """
        if not products:
            return products

        uncached = []
        cached_results = {}

        for i, p in enumerate(products):
            name  = str(p.get("منتج_المنافس") or p.get("name") or "")
            brand = str(p.get("الماركة") or p.get("brand") or "")
            key   = f"CAT:{name.strip().lower()}:{brand.strip().lower()}"
            cached = self._get_cached(key)
            if cached:
                try:
                    cached_results[i] = json.loads(cached)
                except Exception:
                    cached_results[i] = {"gender": "للجنسين", "category": "العطور", "priority": "متوسطة"}
            else:
                uncached.append((i, name, brand, key))

        if uncached:
            # Batch: كل 10 منتجات في طلب واحد
            batch_size = 10
            for batch_start in range(0, len(uncached), batch_size):
                batch = uncached[batch_start: batch_start + batch_size]
                prompt = self._build_categorize_prompt([(b[1], b[2]) for b in batch])
                try:
                    ai_response = self._call_ai(prompt)
                    batch_cats  = self._parse_categorize_response(ai_response, len(batch))
                    for j, (orig_i, name, brand, cache_key) in enumerate(batch):
                        cat = batch_cats[j] if j < len(batch_cats) else {
                            "gender": "للجنسين", "category": "العطور", "priority": "متوسطة"
                        }
                        cached_results[orig_i] = cat
                        self._save_cache(cache_key, json.dumps(cat, ensure_ascii=False))
                except Exception as e:
                    _logger.error("AI categorize batch error: %s", e)
                    for orig_i, _, _, _ in batch:
                        cached_results[orig_i] = {
                            "gender": "للجنسين", "category": "العطور", "priority": "متوسطة"
                        }

        # دمج النتائج
        for i, p in enumerate(products):
            cat = cached_results.get(i, {"gender": "للجنسين", "category": "العطور", "priority": "متوسطة"})
            products[i] = {**p, **cat}

        return products

    def get_section_advice(self, section: str, products_summary: str) -> str:
        """نصيحة AI لقسم كامل — مع Cache."""
        prompt = f"ADVICE:{section}:{products_summary[:200]}"
        cached = self._get_cached(prompt)
        if cached:
            return cached
        try:
            advice_prompt = (
                f"أنت مستشار تسعير ذكي لمتجر عطور سعودي. "
                f"القسم: {section}. ملخص المنتجات: {products_summary[:300]}. "
                f"أعطِ نصيحة تسعير موجزة (100 كلمة) بالعربية."
            )
            result = self._call_ai(advice_prompt)
            self._save_cache(prompt, result)
            return result
        except Exception as e:
            return f"تعذّر الحصول على نصيحة AI: {e}"

    def _build_batch_match_prompt(self, pairs: List[Tuple[str, str]]) -> str:
        pairs_text = "\n".join(
            f'{i+1}. منتجنا: "{our}" | منتج المنافس: "{comp}"'
            for i, (our, comp) in enumerate(pairs)
        )
        return (
            "أنت محلل مطابقة منتجات متخصص في العطور. "
            "لكل زوج منتجات، قرر هل هما نفس المنتج (اسم + ماركة + حجم متطابقة).\n\n"
            f"الأزواج:\n{pairs_text}\n\n"
            "أجب بـ JSON array فقط، مثال:\n"
            '[{"match":true,"confidence":95,"reason":"نفس العطر والحجم"},'
            '{"match":false,"confidence":10,"reason":"ماركة مختلفة"}]\n'
            "لا تضف أي نص خارج الـ JSON."
        )

    def _build_categorize_prompt(self, products: List[Tuple[str, str]]) -> str:
        items = "\n".join(
            f'{i+1}. اسم: "{name}" | ماركة: "{brand}"'
            for i, (name, brand) in enumerate(products)
        )
        return (
            "أنت محلل منتجات عطور. لكل منتج حدد: الجنس، التصنيف، الأولوية.\n\n"
            f"المنتجات:\n{items}\n\n"
            "أجب بـ JSON array فقط:\n"
            '[{"gender":"للرجال","category":"العطور > عطور رجالية","priority":"عالية"},...]\n'
            'gender: للرجال|للنساء|للجنسين | priority: عالية|متوسطة|منخفضة'
        )

    def _parse_batch_match_response(self, response: str, expected: int) -> List[dict]:
        try:
            clean = re.sub(r"```json\s*|\s*```", "", response).strip()
            data  = json.loads(clean)
            if isinstance(data, list):
                return data[:expected]
        except Exception:
            pass
        return [{"match": True, "confidence": 70, "reason": "تعذّر التحليل"}] * expected

    def _parse_categorize_response(self, response: str, expected: int) -> List[dict]:
        try:
            clean = re.sub(r"```json\s*|\s*```", "", response).strip()
            data  = json.loads(clean)
            if isinstance(data, list):
                return data[:expected]
        except Exception:
            pass
        return [{"gender": "للجنسين", "category": "العطور", "priority": "متوسطة"}] * expected

    def _call_ai(self, prompt: str) -> str:
        """يستدعي AI engine مع fallback ذكي."""
        try:
            from engines.ai_engine import call_ai
            result = call_ai(prompt)
            if isinstance(result, dict):
                return result.get("text") or result.get("content") or str(result)
            return str(result)
        except Exception as e:
            raise RuntimeError(f"AI call failed: {e}") from e

    def get_cache_stats(self) -> dict:
        conn = self._conn()
        total  = conn.execute("SELECT COUNT(*) FROM ai_cache").fetchone()[0]
        hits   = conn.execute("SELECT SUM(hit_count) FROM ai_cache").fetchone()[0] or 0
        tokens = conn.execute("SELECT SUM(tokens_used) FROM ai_cache").fetchone()[0] or 0
        conn.close()
        return {"cached_prompts": total, "cache_hits": hits, "total_tokens": tokens}


# ══════════════════════════════════════════════════════════════════════════
#  Data Flow Auditor — يتتبع البيانات من الكشط إلى البطاقة
# ══════════════════════════════════════════════════════════════════════════
class DataFlowAuditor:
    """يتتبع كل مرحلة من مراحل البيانات ويكشف الفقدان."""

    def __init__(self, db_path: str):
        self.db_path = db_path

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.row_factory = sqlite3.Row
        return conn

    def log_stage(
        self,
        session_id: str,
        stage: str,
        input_count: int,
        output_count: int,
        details: dict = None,
    ) -> None:
        lost = max(0, input_count - output_count)
        conn = self._conn()
        conn.execute(
            """INSERT INTO data_flow_audit
               (session_id,stage,input_count,output_count,lost_count,details)
               VALUES (?,?,?,?,?,?)""",
            (session_id, stage, input_count, output_count, lost,
             json.dumps(details or {}, ensure_ascii=False))
        )
        conn.commit()
        conn.close()
        if lost > 0:
            _logger.warning("DataFlow LOSS: session=%s stage=%s lost=%d/%d",
                            session_id, stage, lost, input_count)

    def get_session_report(self, session_id: str) -> List[dict]:
        conn = self._conn()
        rows = conn.execute(
            "SELECT * FROM data_flow_audit WHERE session_id=? ORDER BY id",
            (session_id,)
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def verify_no_loss(self, session_id: str) -> Tuple[bool, str]:
        report = self.get_session_report(session_id)
        if not report:
            return True, "لا بيانات مراجعة"
        total_lost = sum(r["lost_count"] for r in report)
        if total_lost == 0:
            return True, f"✅ لا فقدان في {len(report)} مرحلة"
        stages_with_loss = [
            f"{r['stage']} ({r['lost_count']} مفقود)" for r in report if r["lost_count"] > 0
        ]
        return False, f"⚠️ {total_lost} سجل مفقود في: {', '.join(stages_with_loss)}"


# ══════════════════════════════════════════════════════════════════════════
#  Smart Action Router — التوجيه الذكي للأحداث
# ══════════════════════════════════════════════════════════════════════════
class SmartActionRouter:
    """
    يُدير دورة حياة المنتج بالكامل:
    upload → analysis → sections → processed → (reactivated?)
    """

    def __init__(self, db_path: str):
        self.db_path  = db_path
        self.events   = EventStore(db_path)
        self.watcher  = PriceWatchEngine(db_path, self.events)
        self.batcher  = AISmartBatcher(db_path)
        self.auditor  = DataFlowAuditor(db_path)

    # ── أحداث المستخدم ─────────────────────────────────────────────────

    def on_price_sent_to_make(
        self,
        product_key: str,
        product_name: str,
        competitor: str,
        our_price: float,
        comp_price: float,
        target_price: float,
        session_id: str = "",
    ) -> None:
        """يُسجّل إرسال تحديث سعر لـ Make + يُسجّل للمراقبة."""
        self.events.append(ProductEvent(
            event_type=EventType.PRICE_SENT_MAKE,
            product_key=product_key,
            product_name=product_name,
            competitor=competitor,
            our_price=our_price,
            comp_price=comp_price,
            notes=f"أُرسل لـ Make: {our_price:.0f} → {target_price:.0f} ر.س",
            payload={"target_price": target_price, "section": "send_price"},
            session_id=session_id,
        ))
        # سجّل للمراقبة — إذا نزل المنافس أدنى من target_price ألّح على المستخدم
        self.watcher.register_for_watch(
            product_key, product_name, competitor,
            processed_price=target_price, threshold_pct=3.0
        )

    def on_salla_exported(
        self,
        product_key: str,
        product_name: str,
        competitor: str,
        comp_price: float,
        session_id: str = "",
    ) -> None:
        """يُسجّل تصدير منتج مفقود لسلة → يُرحَّل لتمت المعالجة."""
        self.events.append(ProductEvent(
            event_type=EventType.SALLA_EXPORTED,
            product_key=product_key,
            product_name=product_name,
            competitor=competitor,
            comp_price=comp_price,
            notes="تصدير لسلة → تمت المعالجة",
            session_id=session_id,
        ))

    def on_new_data_uploaded(
        self,
        comp_dfs: Dict[str, Any],
        session_id: str = "",
    ) -> List[dict]:
        """
        يُشغَّل عند كل رفع بيانات جديدة.
        يُعيد قائمة المنتجات التي يجب إعادة تفعيلها.
        """
        # بناء new_comp_data للمقارنة
        new_comp_data: Dict[str, List[dict]] = {}
        for comp_name, df in comp_dfs.items():
            if df is None or (hasattr(df, "empty") and df.empty):
                continue
            records = []
            for _, row in df.iterrows():
                name  = str(row.get("المنتج") or row.get("منتج_المنافس") or row.get("name") or "")
                price = float(str(row.get("السعر") or row.get("سعر_المنافس") or row.get("price") or 0)
                       .replace(",", "") or 0)
                if name:
                    records.append({"name": name, "price": price})
            if records:
                new_comp_data[comp_name] = records

        return self.watcher.check_prices(new_comp_data)

    def run_flow_audit(
        self,
        session_id: str,
        uploaded_count: int,
        matched_count: int,
        missing_count: int,
        corrupted_count: int,
        processed_count: int,
    ) -> Tuple[bool, str]:
        """يُراجع سلامة تدفق البيانات في جلسة كاملة."""
        self.auditor.log_stage(session_id, "upload",   uploaded_count,  uploaded_count, {})
        self.auditor.log_stage(session_id, "matched",  uploaded_count,  matched_count, {})
        self.auditor.log_stage(session_id, "missing",  uploaded_count - matched_count, missing_count, {})
        self.auditor.log_stage(session_id, "corrupted", uploaded_count, uploaded_count - corrupted_count, {})

        total_out = matched_count + missing_count + corrupted_count
        ok, msg = self.auditor.verify_no_loss(session_id)
        return ok, msg

    def get_dashboard_stats(self) -> dict:
        """إحصاءات المنظومة للوحة التحكم."""
        evt_summary = self.events.get_summary()
        watch_count = self.watcher.get_watched_count()
        cache_stats = self.batcher.get_cache_stats()
        return {
            "events": evt_summary,
            "watching": watch_count,
            "ai_cache": cache_stats,
        }


# ══════════════════════════════════════════════════════════════════════════
#  Singleton Factory
# ══════════════════════════════════════════════════════════════════════════
_router_instance: Optional[SmartActionRouter] = None
_router_lock = threading.Lock()


def get_router(db_path: str = None) -> SmartActionRouter:
    """يُعيد instance وحيدة من SmartActionRouter."""
    global _router_instance
    if _router_instance is None:
        with _router_lock:
            if _router_instance is None:
                if db_path is None:
                    import os
                    from utils.data_paths import get_data_db_path
                    db_path = get_data_db_path("smart_events.db")
                _router_instance = SmartActionRouter(db_path)
    return _router_instance


def reset_router() -> None:
    """إعادة تعيين الـ singleton (للاختبارات)."""
    global _router_instance
    _router_instance = None
