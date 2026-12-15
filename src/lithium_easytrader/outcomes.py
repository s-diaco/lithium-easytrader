"""Attempt-scoped DOM evidence. No broker API or acceptance inference from click return."""

from __future__ import annotations

import re
from dataclasses import dataclass

from playwright.async_api import Page

# Runs before the precision wait. A capture-phase *real* submit click establishes
# the generation boundary, so no extra browser command is needed at dispatch.
INSTALL_MONITOR = r"""({groups, submit}) => {
    window.__leOutcome?.stop();
    const css = [], tracked = new Map(), states = new WeakMap();
    const buttons = new Set();
    const buttonSelectors = submit.filter(selector => {
        try {document.querySelectorAll(selector); return true;} catch (_) {return false;}
    });
    let generation = 0, active = false, sequence = 0, dropped = false;
    let pairRemaining = 0, pairStarted = false;
    let journal = [], clicks = [], wake = null;
    const visible = el => {
        if (!el.isConnected) return false;
        const style = getComputedStyle(el), box = el.getBoundingClientRect();
        return style.visibility !== 'hidden' && style.visibility !== 'collapse'
            && (box.width > 0 || box.height > 0);
    };
    const text = el => (el.innerText || el.textContent || '').trim().slice(0, 500);
    const related = (el, records) => records.some(r => {
        if (r.type === 'childList') {
            return [...r.addedNodes, ...r.removedNodes].some(n =>
                n === el || (n.nodeType === 1 && n.contains(el)) || el.contains(n));
        }
        if (r.type === 'attributes') {
            // An unrelated ancestor class change must not reissue an old toast.
            return r.target === el && r.oldValue !== el.getAttribute(r.attributeName);
        }
        return r.target === el || el.contains(r.target);
    });
    const inspect = (records = []) => {
        const prevSeq = sequence, prevDropped = dropped;
        const current = new Map(tracked);
        for (const item of css) {
            for (const el of document.querySelectorAll(item.css_selector || item.selector)) {
                if (item.contains && !text(el).includes(item.contains)) continue;
                const list = current.get(el) || [];
                current.set(el, [...list, item]);
            }
        }
        for (const [el, items] of current) {
            const next = {visible: visible(el), text: text(el)};
            const prev = states.get(el);
            const changed = !prev || next.text !== prev.text || !prev.visible;
            // child/text/visibility mutations can reissue identical toast text.
            if (active && next.visible && (changed || related(el, records))) {
                for (const item of items) {
                    const entry = {generation, sequence: ++sequence, status: item.status,
                        selector: item.selector, text: next.text, observed_ms: performance.now()};
                    if (!journal.some(e => e.generation === generation &&
                        e.selector === entry.selector && e.text === entry.text &&
                        e.observed_ms === entry.observed_ms)) journal.push(entry);
                }
                if (journal.length > 64) {journal = journal.slice(-64); dropped = true;}
            }
            states.set(el, next);
        }
        if (wake && (sequence > prevSeq || dropped !== prevDropped)) {
            const resolve = wake; wake = null; resolve();
        }
    };
    for (const item of groups) {
        try {
            document.querySelectorAll(item.css_selector || item.selector); css.push(item);
        } catch (_) {}
    }
    const observer = new MutationObserver(inspect);
    observer.observe(document.documentElement, {subtree: true, childList: true,
        characterData: true, attributes: true, attributeOldValue: true,
        attributeFilter: ['class', 'style', 'hidden']});
    const onClick = event => {
        const bound = [...buttons].some(el => el === event.target || el.contains(event.target));
        const resolved = buttonSelectors.some(selector => event.target.closest?.(selector));
        if (!bound && !resolved) return;
        const pending = observer.takeRecords();
        if (pairStarted && pairRemaining > 0) {
            inspect(pending);
            pairRemaining--;
            if (pairRemaining === 0) pairStarted = false;
            generation++;
            clicks.push({generation, observed_ms: performance.now(), trusted: event.isTrusted});
            clicks = clicks.slice(-32);
            return;
        }
        active = false; inspect(pending);
        generation++; journal = []; dropped = false; active = true;
        if (pairRemaining > 0) {
            pairRemaining--;
            pairStarted = pairRemaining > 0;
        }
        clicks.push({generation, observed_ms: performance.now(), trusted: event.isTrusted});
        clicks = clicks.slice(-32);
    };
    document.addEventListener('click', onClick, true);
    window.__leOutcome = {
        armPair(count = 2) {
            pairRemaining = Math.max(0, Number(count) || 0);
            pairStarted = false;
        },
        disarmPair() {
            pairRemaining = 0;
            pairStarted = false;
        },
        register(elements, item) {
            // Native selectors can stop matching a reused toast. Do not retain
            // its former status (e.g. a rejection node now showing acceptance).
            const matching = new Set(elements);
            for (const [el, items] of tracked) {
                if (matching.has(el)) continue;
                const remaining = items.filter(i => i.selector !== item.selector);
                if (remaining.length) tracked.set(el, remaining);
                else tracked.delete(el);
            }
            journal = journal.filter(entry => entry.selector !== item.selector ||
                elements.some(el => visible(el) && text(el) === entry.text));
            for (const el of elements) {
                const items = tracked.get(el) || [];
                if (!items.some(i => i.selector === item.selector && i.status === item.status))
                    tracked.set(el, [...items, item]);
                if (!states.has(el) && !active)
                    states.set(el, {visible: visible(el), text: text(el)});
            }
            // Only fallback nodes need retention; disconnected entries are removed.
            for (const el of tracked.keys()) if (!el.isConnected) tracked.delete(el);
            while (tracked.size > 256) tracked.delete(tracked.keys().next().value);
        },
        bind(elements) {for (const el of elements) buttons.add(el);},
        read() {
            inspect(observer.takeRecords());
            return {generation, sequence, journal, clicks, dropped};
        },
        wait(ms, afterSeq = 0, afterDropped = false) {
            if (sequence > afterSeq || (dropped && !afterDropped)) return Promise.resolve();
            return new Promise(resolve => {
                const timer = setTimeout(() => {wake = null; resolve();}, ms);
                wake = () => {clearTimeout(timer); resolve();};
            });
        },
        stop() {
            observer.disconnect(); document.removeEventListener('click', onClick, true);
            pairRemaining = 0; pairStarted = false;
            if (wake) wake();
            tracked.clear(); buttons.clear(); journal = []; clicks = [];
            delete window.__leOutcome;
        }
    };
    inspect();
    return groups.filter(item => !css.includes(item));
}"""


@dataclass(slots=True)
class OutcomeEvidence:
    status: str = "UNKNOWN"
    selector: str = ""
    text: str = ""
    reason: str = "no_fresh_signal"
    source: str = "dom_observer"
    observed_ms: float | None = None
    click_ms: float | None = None
    generation: int = 0
    click_trusted: bool | None = None
    signals: tuple[dict[str, object], ...] = ()


class OutcomeMonitor:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.fallback: list[dict[str, str]] = []
        self.last = OutcomeEvidence()
        self._last_sequence: int = 0
        self._last_dropped: bool = False

    @classmethod
    async def install(
        cls, page: Page, success: list[str], errors: list[str], submit: list[str]
    ) -> OutcomeMonitor:
        monitor = cls(page)
        groups = [
            {"selector": s, "status": status}
            for status, selectors in (("SUBMITTED", success), ("FAILED", errors))
            for s in selectors
        ]
        # A deliberately small, tested subset of Playwright's text engine: retain
        # a contextual CSS base and literal text filter. Everything else stays native.
        for item in groups:
            match = re.fullmatch(r"(.+):has-text\(([\"'])(.*?)\2\)", item["selector"])
            if match:
                item["css_selector"] = match[1]
                item["contains"] = match[3]
        monitor.fallback = await page.evaluate(
            INSTALL_MONITOR, {"groups": groups, "submit": submit}
        )
        await monitor.refresh_fallback()
        for selector in submit:
            try:
                await page.locator(selector).evaluate_all("els => window.__leOutcome.bind(els)")
            except Exception:
                continue
        return monitor

    async def refresh_fallback(self) -> None:
        for item in self.fallback:
            try:
                await self.page.locator(item["selector"]).evaluate_all(
                    "(els, item) => window.__leOutcome.register(els, item)", item
                )
            except Exception:
                continue

    async def read(self, *, prefer_submitted: bool = False) -> OutcomeEvidence:
        await self.refresh_fallback()
        data = await self.page.evaluate("() => window.__leOutcome?.read()")
        if data is None:
            self.last = OutcomeEvidence(reason="observer_unavailable")
            return self.last
        self._last_sequence = int(data.get("sequence", 0))
        self._last_dropped = bool(data.get("dropped", False))
        entries = data["journal"]
        clicks = data["clicks"]
        click_trusted = bool(clicks[-1]["trusted"]) if clicks and "trusted" in clicks[-1] else None
        click_by_gen = {
            c.get("generation"): c.get("observed_ms")
            for c in clicks
            if c.get("observed_ms") is not None
        }
        fallback_click_ms = clicks[-1].get("observed_ms") if clicks else None
        signals_list: list[dict[str, object]] = []
        for entry in entries[-8:]:
            obs_ms = entry.get("observed_ms")
            ref_ms = click_by_gen.get(entry.get("generation"), fallback_click_ms)
            after_click_ms = (
                round(float(obs_ms) - float(ref_ms), 2)
                if obs_ms is not None and ref_ms is not None
                else None
            )
            signals_list.append(
                {
                    "status": str(entry.get("status", "")),
                    "selector": str(entry.get("selector", "")),
                    "text": str(entry.get("text", ""))[:200],
                    "generation": int(entry.get("generation", 0)),
                    "observed_ms": obs_ms,
                    "after_click_ms": after_click_ms,
                }
            )
        common = {
            "generation": data["generation"],
            "click_ms": clicks[-1]["observed_ms"] if clicks else None,
            "click_trusted": click_trusted,
            "signals": tuple(signals_list),
        }
        if data["dropped"]:
            self.last = OutcomeEvidence(reason="conflicting_or_overflowed_evidence", **common)
            return self.last

        def weak_failure(entry: dict) -> bool:
            selector = str(entry.get("selector", ""))
            return entry.get("status") == "FAILED" and (
                selector.startswith(":text(") or selector.startswith("text=")
            )

        submitted = [entry for entry in entries if entry.get("status") == "SUBMITTED"]
        strong_failed = any(
            entry.get("status") == "FAILED" and not weak_failure(entry) for entry in entries
        )
        # A weak خطا match is not a second status. A pair treats a real fill as
        # the result even when the other click was rejected.
        if submitted and (prefer_submitted or not strong_failed):
            entry = submitted[-1]
            self.last = OutcomeEvidence(
                status="SUBMITTED",
                selector=entry["selector"],
                text=entry["text"],
                reason="fresh_indicator",
                observed_ms=entry["observed_ms"],
                **common,
            )
            return self.last
        decisive = [entry for entry in entries if not weak_failure(entry)]
        statuses = {entry["status"] for entry in decisive}
        if len(statuses) > 1:
            self.last = OutcomeEvidence(reason="conflicting_or_overflowed_evidence", **common)
        elif decisive:
            entry = decisive[-1]
            self.last = OutcomeEvidence(
                status=entry["status"],
                selector=entry["selector"],
                text=entry["text"],
                reason="fresh_indicator",
                observed_ms=entry["observed_ms"],
                **common,
            )
        elif any(weak_failure(entry) for entry in entries):
            entry = next(entry for entry in reversed(entries) if weak_failure(entry))
            # A generic text search for an error is not proof this order was rejected.
            self.last = OutcomeEvidence(
                status="UNKNOWN",
                selector=entry["selector"],
                text=entry["text"],
                reason="weak_error_indicator",
                observed_ms=entry["observed_ms"],
                **common,
            )
        else:
            self.last = OutcomeEvidence(**common)
        return self.last

    async def wait(self, seconds: float) -> None:
        await self.page.evaluate(
            "([ms, seq, dropped]) => window.__leOutcome?.wait(ms, seq, dropped)",
            [seconds * 1000, self._last_sequence, self._last_dropped],
        )

    async def close(self) -> None:
        await self.page.evaluate("() => window.__leOutcome?.stop()")
