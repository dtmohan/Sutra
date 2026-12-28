"""Render supported output claims against explicit alternatives in their own citations."""
import re

from assessment_verification import return_field_analysis


# These words locate claims about an output. They never determine which operand wins.
_OUTPUT = re.compile(
    r'\b(?:return(?:s|ed|ing)?|response|outputs?|yields?|reus(?:e[sd]?|ing)|'
    r'(?:updat|replac|overwrit|refresh)(?:e|es|ed|ing|s)?\b.{0,140}\b(?:from|with|using)|'
    r'takes? precedence|wins?|falls? back|'
    r'defaults? to|comes? from|sourced from|(?:is|are) (?:always )?(?:fresh|cached)\b)\b', re.I)
# A statement can also assert provenance without an output verb ("always A,
# never B"). Require a source operand named by this return for that reading.
_EXCLUSIVE = re.compile(r'\b(?:always|never|only|every|except|guaranteed?|regardless|rather|instead|not)\b', re.I)
_COMPUTATION = re.compile(r'\b(?:(?:(?:re)?(?:comput|calculat|evaluat)|execut|invok)(?:e[sd]?|ing)|'
                          r'call(?:s|ed|ing)?|runs?|running)\b', re.I)
_ORIGIN = re.compile(r'\b(?:from|via)\s+', re.I)
_SENTENCE = re.compile(r'[;!?]|\.(?=\s|$)')
_RETURN_CONTEXT = re.compile(r'\b(?:return(?:s|ed|ing)?|response|output)\b', re.I)
_ASSIGNMENT = re.compile(r'^\s*(?:(?:it|then|also)\s+)*(?:updat(?:e[sd]?|ing)|replac(?:e[sd]?|ing)|'
                         r'overrid(?:e[sd]?|ing)|overwrit(?:e[sd]?|ing))\b', re.I)
_CLAUSE = re.compile(r'\b(?:whereas|while|but)\b|'
                     r'\bto\s+(?=(?:re)?(?:compute|calculate|evaluate)\b)|'
                     r'\b(?:after|before)\s+(?=(?:re)?(?:comput|calculat|evaluat)ing\b)|'
                     r'\band\s+(?=(?:also\s+)?(?:returns?|yields?|(?:re)?computes?|calculates?)\b)', re.I)
_IDENTIFIER = r'[A-Za-z_$][\w$]*'
_CONDITIONAL_PROPERTY = re.compile(r'(?<![\w$])(' + _IDENTIFIER + r')\s*:\s*'
                                   + _IDENTIFIER + r'(?:\s*\.\s*' + _IDENTIFIER + r')*\s*\?\?')
_NAME = re.compile(_IDENTIFIER + r'(?:\.' + _IDENTIFIER + r')*')


def _mentions(names, field):
    # A bare name can refer to a field. An explicitly qualified different name cannot.
    lower = field.lower()
    leaf = lower.rsplit('.', 1)[-1]
    return lower in names or leaf in names or ('.' in lower and any(n.endswith('.' + lower) for n in names))


def _direct_fields(fact, names):
    direct = fact['direct']
    fallback = fact['fallback']
    siblings = {key for key, value in direct.items() if '.' in fallback and '.' in value
                and value.rsplit('.', 1)[0] == fallback.rsplit('.', 1)[0]}
    return {key: value for key, value in direct.items() if _mentions(names, key) or siblings == {key}}


def _describe(fact, names):
    field, left, right = (fact[key] for key in ('field', 'preferred', 'fallback'))
    context = 'In the cited return'
    if fact.get('function'):
        context += ' from `' + fact['function'] + '`'
    guards = fact.get('guards') or ()
    if len(guards) == 1 and re.fullmatch(_IDENTIFIER, guards[0]):
        context += ' inside `if (' + guards[0] + ')`'
    text = (f'{context}, `{field}` uses `{left}` unless that value is null or undefined. '
            f'In either of those cases it uses `{right}`.')
    for key, value in _direct_fields(fact, names).items():
        text += f' The same return sets `{key}` directly from `{value}`.'
    return text


class ReturnClaimPublication:
    """Analyze each cited source at most once in this publication. All reads use delivered text."""

    def __init__(self, evidence, *, scoped=True):
        self.evidence = evidence
        self.scoped = scoped
        self.analysis = {}

    def project(self, text, source_ids, *, locations=None):
        """Return source-derived wording, or None to retain the existing model-reviewed text."""
        output_names = set()
        clauses = []
        for sentence in _SENTENCE.split(text):
            describes_return = _RETURN_CONTEXT.search(sentence)
            for clause in _CLAUSE.split(sentence):
                words = {n.lower() for n in _NAME.findall(clause)}
                if _OUTPUT.search(clause) or (describes_return and _ASSIGNMENT.match(clause)):
                    output_names.update(words)
                    clauses.append((words, None))
                elif not _COMPUTATION.search(clause):
                    # Match the named source of a value independently of the verb
                    # the writer used. Restrict attribution to the same clause.
                    origins = {n.lower() for tail in _ORIGIN.split(clause)[1:] for n in _NAME.findall(tail)[:4]}
                    if _EXCLUSIVE.search(clause):
                        origins.update(words)
                    if origins:
                        clauses.append((words, origins))
        if not clauses:
            return None
        facts = {}
        sites = {}
        uncertain = set()
        names = set.union(*(words for words, _ in clauses))
        for eid in dict.fromkeys(source_ids):
            unit = self.evidence.get(eid)
            if not unit or '??' not in unit.get('text', ''):
                continue
            if eid not in self.analysis:
                self.analysis[eid] = return_field_analysis(unit, scoped=self.scoped)
            analysis = self.analysis[eid]
            for fact in analysis['facts']:
                operands = {v.lower() for v in (fact['preferred'], fact['fallback']) if '.' in v}
                roots = {v.split('.')[0].lower() for v in (fact['preferred'], fact['fallback'])}
                if any((_mentions(words, fact['field']) or words & operands)
                       and (origins is None or origins & (operands | roots)) for words, origins in clauses):
                    facts[unit['path'], fact['line'], fact['field']] = fact
                    sites.setdefault(eid, set()).add(fact['line'])
                    if self.scoped:
                        sites[eid].update(fact['direct_lines'][key] for key in _direct_fields(fact, names))
            for field in analysis.get('unresolved', ()):
                if _mentions(output_names, field):
                    uncertain.add(field)
            if analysis['status'] in ('incomplete', 'unavailable'):
                # When the parser cannot certify an excerpt, a lexical candidate can
                # justify an open question. It cannot justify asserting either value.
                known = {f['field'].rsplit('.', 1)[-1] for f in analysis['facts']}
                for field in _CONDITIONAL_PROPERTY.findall(unit['text']):
                    if field not in known and _mentions(output_names, field):
                        uncertain.add(field)
        if uncertain:
            listed = ', '.join('`' + key + '`' for key in sorted(uncertain))
            return f'The return rule for {listed} could not be verified from this excerpt.'
        if not facts:
            return None
        # A model may cite overlapping receipts for the same return. Distinct
        # return sites for the same field require identifying the applicable branch.
        by_field = {}
        for fact in facts.values():
            key = fact['field'].rsplit('.', 1)[-1]
            if key in by_field:
                return f'The cited code has multiple return sites for `{key}`. Which one applies here is unresolved.'
            by_field[key] = fact
        if locations is not None:
            for eid, lines in sites.items():
                locations.setdefault(eid, set()).update(lines)
        return ' '.join(_describe(fact, names) for fact in by_field.values())
