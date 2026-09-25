"""Ітеративне навчання: LLM пропонує ПРАВИЛА, а не відповіді для окремих рядків.

Цикл однієї ітерації:
  1. залишок (те, що не закрив трек А) згортається в патерни;
  2. LLM отримує по одному представнику різних назв зі словника — не шість варіантів однієї марки;
  3. відповідь LLM — кандидат на правило: суббренд + аліас (фрагмент тексту-ознака);
  4. кандидат перевіряється на несуперечливість перед тим, як стати правилом;
  5. прийняті правила додаються у словник, трек А ПЕРЕЗАПУСКАЄТЬСЯ по залишку.

Виграш у тому, що аліас узагальнює краще за патерн: одне правило закриває всі
написання, де воно трапляється, а не лише свій кластер. Тому кількість викликів
LLM залежить від числа ітерацій, а не від числа рядків.
"""
import collections

from .textnorm import fold, skeleton


def _soft(s):
    """fold плюс и→і. У митних описах ці літери плутають, а таксономія тримає одну."""
    return fold(s).replace("И", "I")


def _representatives_diverse(clusters, taxonomy, batch, tried, skipped):
    """Один найбільший скелет на кожну назву з таксономії, далі — решта за розміром.

    Інакше партія з шести викликів — це шість написань однієї марки.
    """
    usable = []
    for key, frags in clusters:
        if key in tried:
            continue
        if key in skipped:
            continue
        sample = min(frags, key=len)
        usable.append((key, sample, len(frags)))

    chosen = []
    seen = set()
    for sb in sorted(taxonomy, key=lambda name: len(_soft(name)), reverse=True):
        needle = _soft(sb)
        if len(needle) < 3:
            continue
        for key, sample, size in usable:
            if key in seen:
                continue
            if needle in _soft(sample):
                chosen.append((key, sample, size))
                seen.add(key)
                break
    chosen.sort(key=lambda item: -item[2])
    out = chosen[:batch]
    if len(out) < batch:
        have = {item[0] for item in out}
        for item in usable:
            if item[0] in have:
                continue
            out.append(item)
            if len(out) >= batch:
                break
    return out


def _ngrams(s, n=3):
    return {s[i:i + n] for i in range(max(len(s) - n + 1, 1))}


def shortlist(fragment, subbrands, size=40):
    """Кандидати для промпта: 40 найсхожіших суббрендів замість усіх 226.

    Модель краще впізнає «ROTYS» як «Rotis», коли варіант стоїть поруч у
    короткому списку, а не губиться серед двох сотень. Плюс економія токенів."""
    if not size or size >= len(subbrands):
        return sorted(subbrands)
    f = fold(fragment)
    fg = _ngrams(f)
    scored = []
    for sb in subbrands:
        g = _ngrams(fold(sb))
        if not g:
            continue
        scored.append((len(g & fg) / len(g), sb))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return sorted(sb for _, sb in scored[:size])


class Candidate:
    __slots__ = ("alias", "subbrand", "confidence", "is_new", "proposed", "support",
                 "status", "reason", "sample")

    def __init__(self, alias, subbrand, confidence=0.0, is_new=False, proposed="", sample=""):
        self.alias, self.subbrand = (alias or "").strip(), (subbrand or "").strip()
        self.confidence, self.is_new, self.proposed = confidence, is_new, proposed
        self.support, self.status, self.reason, self.sample = 0, "pending", "", sample


class LlmCancelled(Exception):
    """Користувач відхилив партію до мережевого виклику."""


def describe_llm_plan(llm, calls, total_chars):
    """Текст підтвердження: що саме піде в модель, без самого виклику."""
    model = getattr(llm, "model", None) or getattr(llm, "name", "—")
    loc = getattr(llm, "location", None)
    rough = max(total_chars // 4, 1) if calls else 0
    lines = [
        "LLM-запит ще не надіслано.",
        f"Модель     : {model}" + (f" ({loc})" if loc else ""),
        f"Викликів   : {len(calls)} (представники патернів, не рядки файла)",
        f"Символів   : {total_chars} у промптах (грубо ~{rough} вхідних токенів, chars/4)",
        "Відповідь  : коротке JSON-правило на кожен виклик.",
        "",
    ]
    for i, c in enumerate(calls, start=1):
        frag = c["fragment"].replace("\n", " ")
        if len(frag) > 160:
            frag = frag[:157] + "..."
        lines.append(f"{i}. кластер {c['cluster']} ряд. · суббрендів у промпті: {c['enum_size']}")
        lines.append(f"   {frag}")
    return "\n".join(lines)


class LearningLoop:
    """Перетворює відповіді LLM на перевірені правила словника."""

    def __init__(self, project, matcher, llm, *, min_gain=0.01, min_alias_len=3,
                 corpus=(), confirm=None, input_token_limit=None):
        cfg = (project.rules.get("llm") or {})
        self.p = project
        self.matcher = matcher
        self.llm = llm
        self.max_iterations = cfg.get("max_iterations", 5)
        self.batch = cfg.get("batch", 20)
        self.min_support = cfg.get("min_support", 1)
        self.max_alias_len = cfg.get("max_alias_len", 40)
        self.max_df = cfg.get("max_alias_document_frequency", 0.15)
        self.max_digit_share = cfg.get("max_digit_share", 0.7)
        self.blocked = {s.strip().lower() for s in cfg.get("blocked_subbrands", [])}
        self.min_gain = min_gain
        self.min_alias_len = min_alias_len
        self.corpus = [fold(x) for x in corpus]     # для оцінки «загальності» аліаса
        self.shortlist_size = cfg.get("enum_shortlist", 40)
        self.barren_limit = cfg.get("stop_after_barren_iterations", 2)
        self.confirm = confirm
        self.input_token_limit = input_token_limit
        self.new_entities = []
        self._skipped = set()
        self._by_fold = {fold(sb): sb for sb in project.taxonomy}
        self.accepted = []
        self.rejected = []
        self.llm_calls = 0
        self.iterations = 0
        self.transport_error = None
        self.recovered = 0

    # ── перевірка кандидата ────────────────────────────────────────────────
    def _check(self, c, residual, resolved):
        """resolved: список (fragment, subbrand) з треку А — на них перевіряємо конфлікти."""
        f = fold(c.alias)
        if not c.subbrand:
            c.status, c.reason = "rejected", "new_entity" if c.is_new else "порожній суббренд"
            return False
        if c.subbrand not in self.p.taxonomy:
            c.status, c.reason = "rejected", f"суббренду немає в таксономії: {c.subbrand}"
            return False
        if c.subbrand.strip().lower() in self.blocked:
            c.status, c.reason = "rejected", f"суббренд-заглушка: {c.subbrand}"
            return False
        if len(c.alias) > self.max_alias_len:
            c.status, c.reason = "rejected", "аліас задовгий — це опис, а не марка"
            return False
        digits = sum(ch.isdigit() for ch in f)
        if not any(ch.isalpha() for ch in f) or (f and digits / len(f) > self.max_digit_share):
            c.status, c.reason = "rejected", f"схоже на артикул, а не марку: {c.alias!r}"
            return False
        if len(f) < self.min_alias_len:
            c.status, c.reason = "rejected", f"аліас закороткий: {c.alias!r}"
            return False
        if f not in fold(c.sample):
            # захист від вигаданого тексту: аліас має бути шматком самого фрагмента
            c.status, c.reason = "rejected", "аліаса немає у фрагменті"
            return False
        if f in self.matcher.exact:
            c.status, c.reason = "rejected", "аліас уже у словнику"
            return False
        # Головний тест на «загальність»: скільки РІЗНИХ суббрендів мають у своєму
        # тексті цей аліас. Родове слово («мінеральної», «rock wool») трапляється в
        # позиціях багатьох брендів — саме це його й видає, а не просто частота.
        owners = {sb for frag, sb in resolved if f in fold(frag)}
        if len(owners) > 1:
            c.status = "rejected"
            c.reason = f"родове слово — трапляється у {len(owners)} різних суббрендів"
            return False
        if owners and next(iter(owners)) != c.subbrand:
            c.status, c.reason = "rejected", f"конфлікт із вже розпізнаним: {next(iter(owners))}"
            return False
        if self.corpus:
            df = sum(1 for x in self.corpus if f in x) / len(self.corpus)
            if df > self.max_df and not owners:      # страховка для холодного старту
                c.status = "rejected"
                c.reason = f"занадто загальний аліас (у {df:.0%} позицій): {c.alias!r}"
                return False
        c.support = sum(1 for frag in residual if f in fold(frag))
        if c.support < self.min_support:
            c.status, c.reason = "rejected", "нульова підтримка"
            return False
        c.status = "accepted"
        return True

    # ── одна ітерація ──────────────────────────────────────────────────────
    def _representatives(self, residual, tried):
        clusters = collections.defaultdict(list)
        for frag in residual:
            clusters[skeleton(frag)].append(frag)
        order = sorted(clusters.items(), key=lambda kv: -len(kv[1]))
        skipped = set()
        for key, _frags in order:
            if key in self.known_non_products:
                self._skipped.add(key)
                skipped.add(key)
        return _representatives_diverse(
            order, self.p.taxonomy, self.batch, tried, skipped)

    known_non_products = frozenset()

    def run(self, fragments, resolved_pairs):
        """fragments: нерозпізнані фрагменти. Повертає map fragment -> (subbrand, 'llm').

        resolved_pairs: [(fragment, subbrand)] з треку А — база для перевірки конфліктів.
        """
        residual = list(fragments)
        resolved_by_llm = {}
        tried = set()
        all_subbrands = sorted(self.p.taxonomy)
        start = len(residual)
        barren = 0
        if not start:
            return resolved_by_llm

        for _ in range(self.max_iterations):
            reps = self._representatives(residual, tried)
            if not reps:
                break
            self.iterations += 1
            samples = [r[1] for r in reps]
            enums = [shortlist(s, all_subbrands, self.shortlist_size) for s in samples]
            calls = []
            total_chars = 0
            input_tokens = 0
            from .extract_llm import PROMPT
            from .llm_budget import assess_prompt, estimate_tokens, resolve_input_limit
            for (_key, sample, size), enum in zip(reps, enums):
                text = PROMPT.format(
                    enum="\n".join(f"- {x}" for x in enum), fragment=sample)
                total_chars += len(text)
                input_tokens += estimate_tokens(text)
                calls.append({
                    "fragment": sample, "cluster": size, "enum_size": len(enum),
                })
            if self.confirm is not None:
                text = describe_llm_plan(self.llm, calls, total_chars)
                model = getattr(self.llm, "model", None) or getattr(self.llm, "name", "—")
                limit, _ceiling, note = resolve_input_limit(self.input_token_limit)
                budget = assess_prompt(input_tokens, len(calls), limit)
                payload = {
                    "text": text,
                    "model": model,
                    "location": getattr(self.llm, "location", None) or "—",
                    "calls": calls,
                    "total_chars": total_chars,
                    "rough_tokens": input_tokens,
                    **budget,
                    "limit_note": note,
                }
                if not self.confirm(payload):
                    raise LlmCancelled(text)
            tried.update(r[0] for r in reps)
            answers = self.llm.extract_each(
                [(s, shortlist(s, all_subbrands, self.shortlist_size)) for s in samples])
            self.llm_calls += len(samples)

            errs = [a for a in answers if a and a.get("_error")]
            if errs and (len(errs) == len(answers) or any(a.get("_fatal") for a in errs)):
                # це не «кандидати не пройшли», а зламана конфігурація — зупиняємось
                self.transport_error = errs[0]["_error"]
                break

            new_rules = []
            for (key, sample, size), a in zip(reps, answers):
                if not a or a.get("_error"):
                    self.rejected.append(Candidate("", "", sample=sample))
                    self.rejected[-1].status = "rejected"
                    self.rejected[-1].reason = (a or {}).get("_error", "порожня відповідь")[:120]
                    continue
                c = Candidate(a.get("alias"), a.get("subbrand"), a.get("confidence", 0.0),
                              a.get("is_new_entity", False), a.get("proposed_subbrand", ""),
                              sample=sample)
                # Модель нерідко каже «нова сутність» і тут же називає те, що в
                # таксономії вже є («Марка 135» -> пропозиція "IZOVAT 135").
                # Якщо назва збігається з наявним суббрендом — це не нова сутність.
                if (c.is_new or not c.subbrand) and c.proposed:
                    hit = self._by_fold.get(fold(c.proposed))
                    if hit:
                        c.subbrand, c.is_new = hit, False
                        self.recovered += 1
                if c.is_new or not c.subbrand:
                    self.new_entities.append(
                        {"proposed": a.get("proposed_subbrand", ""), "alias": c.alias,
                         "cluster_size": size, "sample": sample[:300],
                         "pattern": key})
                if self._check(c, residual, resolved_pairs):
                    new_rules.append(c)
                    self.accepted.append(c)
                else:
                    self.rejected.append(c)

            if not new_rules:
                barren += 1
                if barren >= self.barren_limit:
                    break              # ітерації перестали давати правила — не палимо виклики
                continue
            barren = 0

            # правила потрапляють у словник і трек А перезапускається по залишку
            for c in new_rules:
                self.matcher.add_alias(c.alias, c.subbrand)

            before = len(residual)
            still = []
            for frag in residual:
                sb, kind, _ = self.matcher.match(frag)
                if sb:
                    resolved_by_llm[frag] = sb
                else:
                    still.append(frag)
            residual = still
            gain = (before - len(residual)) / max(start, 1)
            if not residual or gain < self.min_gain:
                break
        return resolved_by_llm

    def summary(self):
        by_reason = collections.Counter(c.reason for c in self.rejected)
        if self.transport_error:
            return {
                "Ітерацій навчання": self.iterations,
                "Викликів LLM": self.llm_calls,
                "Прийнято правил": len(self.accepted),
                "УВАГА: LLM недоступний": self.transport_error[:300],
            }
        return {
            "Ітерацій навчання": self.iterations,
            "Викликів LLM": self.llm_calls,
            "Прийнято правил": len(self.accepted),
            "Відхилено кандидатів": len(self.rejected),
            "Пропущено відомих «не наш товар»": len(self._skipped),
            "«Нових сутностей», що вже є в таксономії": self.recovered,
            "Причини відхилення": "; ".join(f"{r}×{n}" for r, n in by_reason.most_common(4)) or "—",
        }
