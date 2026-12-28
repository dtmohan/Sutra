"""Bounded, best-effort diagnostic events. Never a source of protocol authority."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import sys
import time
from itertools import islice

ACTIVE = ContextVar('sutra_model_activity', default=None)
MAX_THINKING = 16000


def _source_anchor(path, line=None):
    if (not isinstance(path, str) or not 0 < len(path) <= 240
            or any(part in ('', '.', '..') for part in path.split('/'))
            or not all(char.isalnum() or char in '/-_. ' for char in path)):
        return {}
    anchor = {'path': path}
    if type(line) is int and 1 <= line <= 2147483647:
        anchor['line'] = line
    return anchor


def _writer_paragraphs(groups):
    for group in islice(groups.values(), 3):
        if isinstance(group, list):
            yield from islice(group, 3)
        elif isinstance(group, dict):
            yield from islice(group.get('findings', ()), 3)
            yield from islice(group.get('next_step', ()), 1)


def _cited_excerpt(paragraph, payload):
    sentences = paragraph.get('sentences') or [paragraph]
    sentence = sentences[0]
    ids = sentence.get('sources') or [sentence.get('source')]
    source = payload.get('evidence', {}).get(ids[0], {})
    return _source_anchor(source.get('path'), source.get('start_line'))


def _child_anchor(citations, payload):
    if not citations:
        return {}
    cited = citations[0]
    path, quote = cited.get('path'), cited.get('quote')
    excerpt = payload.get('excerpts', {}).get(path)
    if not isinstance(quote, str) or not quote or not isinstance(excerpt, str) or quote not in excerpt:
        return {}
    span = (payload.get('excerpt_spans', {}).get(path)
            or payload.get('excerpt_locations', {}).get(path, {}))
    start = span.get('start_line')
    if type(start) is int and start > 0 and excerpt.count(quote) == 1:
        prior_lines = len((excerpt[:excerpt.index(quote)] + 'x').splitlines()) - 1
        return _source_anchor(path, start + prior_lines)
    return _source_anchor(path)


def _claim_counts(proposal):
    verdicts = proposal.get('verdicts', proposal.get('claims', {}))
    values = verdicts.values() if isinstance(verdicts, dict) else ()
    if 'verdict' in proposal:
        values = (proposal['verdict'],)
    counts = dict(supported=0, contradicted=0, insufficient=0)
    for verdict in islice(values, 256):
        if isinstance(verdict, dict):
            verdict = verdict.get('verdict')
        if verdict in ('supported_alone', 'supported'):
            counts['supported'] += 1
        elif verdict in ('insufficient', 'insufficient_evidence'):
            counts['insufficient'] += 1
        elif verdict == 'contradicted':
            counts['contradicted'] += 1
    relevance = proposal.get('request_relevance')
    if relevance in ('directly_answers', 'off_topic'):
        counts['relevance'] = relevance
    return counts


def call_outcome(role, payload, result, failure=None):
    """Project only allowlisted structure of an already settled invocation."""
    base = {'version': 1}
    if not result['admission']['admitted']:
        reasons = ('output_limit', 'timeout', 'resource_wait', 'invalid_response', 'provider_error')
        return dict(base, kind='call_withheld', reason=failure if failure in reasons else 'not_admitted')
    proposal = result.get('accepted_output') or {}
    if role == 'architect':
        tool = proposal.get('tool') or {}
        kind = tool.get('kind')
        if kind in ('read', 'search', 'list'):
            detail = dict(base, kind='tool_requested', tool=kind)
            target = tool.get('target')
            if kind == 'read' and target in (payload.get('repository') or {}).get('catalog', ()):
                detail.update(_source_anchor(target, tool.get('line')))
            return detail
        if kind in ('report', 'clarify'):
            return dict(base, kind='report_prepared' if kind == 'report' else 'clarification_requested')
    if role == 'section_writer':
        if isinstance(proposal.get('sections'), dict):
            paragraphs = list(_writer_paragraphs(proposal['sections']))
            anchor = _cited_excerpt(paragraphs[0], payload) if paragraphs else {}
            return dict(base, kind='draft_prepared', paragraphs=len(paragraphs), **anchor)
        claims = proposal.get('claims', ())
        anchor = _cited_excerpt(claims[0], payload) if claims else {}
        return dict(base, kind='draft_prepared', claims=min(len(claims), 256), **anchor)
    if role in ('section_reviewer', 'report_reviewer'):
        anchor = _cited_excerpt(payload.get('claim', {}), payload)
        return dict(base, kind='claims_checked', **_claim_counts(proposal), **anchor)
    if role == 'subagent':
        kind = 'child_checkpoint' if proposal.get('slice_status') == 'continue' else 'child_report'
        citations = proposal.get('citations', ())
        return dict(base, kind=kind, citations=min(len(citations), 256), **_child_anchor(citations, payload))
    if role == 'conversation' and proposal.get('intent') in ('workspace', 'conversation', 'document'):
        return dict(base, kind='route_selected', route=proposal['intent'])
    if role == 'review_reader':
        reads = proposal.get('reads', ())
        anchor = {}
        if reads and reads[0].get('path') in payload.get('readable_files', ()):
            anchor = _source_anchor(reads[0]['path'], reads[0].get('line'))
        return dict(base, kind='source_reads_selected', reads=len(reads), **anchor)
    if role == 'chat_reviewer' and isinstance(proposal.get('report'), dict):
        return dict(base, kind='report_prepared')
    return dict(base, kind='call_completed')


class Activity:
    def __init__(self, envelope):
        self.identity = {key: envelope.get(key) for key in
                         ('id', 'model', 'role', 'run_id', 'session')}
        self.identity['node_id'] = (envelope.get('orchestration') or {}).get('node_id')
        self.seq = 0
        self.pending = ''
        self.shown = 0
        self.total = 0
        self.last = 0
        self.progress = None
        self.progress_final = None
        try:
            from generation_progress import Progress
            self.progress = Progress()
        except Exception:
            pass  # Optional observation must not prevent model dispatch.

    def emit(self, kind, **data):
        self.seq += 1
        if os.environ.get('SUTRA_ACTIVITY') != '1':
            return
        event = dict(self.identity, seq=self.seq, kind=kind, **data)
        try:
            sys.stderr.write('SUTRA_EVENT ' + json.dumps(event, ensure_ascii=True) + '\n')
            sys.stderr.flush()
        except (OSError, ValueError):
            pass  # A closed diagnostic consumer must not alter a policy decision.

    def thinking(self, text):
        self.total += len(text)
        if self.progress is not None:
            try:self._progress_notice(self.progress.feed(text))
            except Exception:self.progress = None
        available = max(0, MAX_THINKING - self.shown - len(self.pending))
        self.pending += text[:available]
        if time.monotonic() - self.last >= .2 or len(self.pending) >= 2048:
            self.flush()

    def flush(self):
        while self.pending:
            part, self.pending = self.pending[:2048], self.pending[2048:]
            self.shown += len(part)
            self.emit('thinking', text=part)
        self.last = time.monotonic()

    def _progress_notice(self, value):
        if value.get('alert'):
            from karma_adapter import KarmaAdapter
            self.emit('progress', generation_progress=value,
                      kernel=KarmaAdapter().generation_progress(value))

    def progress_snapshot(self, *, finish=False):
        if self.progress is None:
            return None
        try:
            if finish and self.progress_final is None:
                self.progress_final = self.progress.finish()
                self._progress_notice(self.progress_final)
            value = self.progress_final if self.progress_final is not None else self.progress.snapshot()
            return value if value.get('received_chars') else None
        except Exception:
            self.progress = None
            return None

    def finish(self, admitted, usage, *, outcome=None):
        self.flush()
        progress = self.progress_snapshot(finish=True)
        self.emit('finish', status='accepted' if admitted else 'withheld',
                  usage=usage, thinking_chars=self.total,
                  display_truncated=self.total > self.shown,
                  **({'outcome': outcome} if outcome is not None else {}),
                  **({'generation_progress': progress} if progress is not None else {}))


@contextmanager
def scope(envelope):
    activity = Activity(envelope)
    token = ACTIVE.set(activity)
    activity.emit('start', status='generating',
                  budget=envelope.get('budget_profile', {}))
    try:
        yield activity
    finally:
        activity.flush()
        ACTIVE.reset(token)


def thinking_control(info, preference):
    """Use advertised controls, without inventing a named reasoning level."""
    values = info.get('thinking', {}).get('values', [])
    if preference == 'off':
        return False  # Ollama uses its lowest level if disabling is unsupported.
    if preference == 'model-default':
        return None
    if preference == 'adaptive':
        from reasoning_policy import capabilities, make
        return make(capabilities(info), preference)['requested']
    if preference != 'on':
        raise ValueError('Unknown thinking preference')
    if True in values:
        return True
    for level in ('low', 'medium', 'high', 'xhigh'):
        if level in values:
            return level
    return next((v for v in values if isinstance(v, str)), False)
