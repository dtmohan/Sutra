"""Explicit facts in v11 need evidence for the relationship, beyond the presence of both names."""
import unittest

from review_identifiers import cited_relationships_present, code_without_comments
from section_synthesis import _review_indexes


def sentence(text, *sources):
    return {'text': text, 'sources': list(sources)}


class CitedRelationships(unittest.TestCase):
    def setUp(self):
        # Relative positions and declaration lines from receipt e792be0f9df2b.
        self.evidence = {'rules': {'path': 'shared/rules.ts', 'text': """
  /** No longer set: strength now lives in `grade`. Kept so older saved results still read. */
  modifier?: string;
  band?: FlowBand;
}
/** What a line looks like at one end of the birth-time band, when it differs from the stated time. */
export interface BandEdge {
  /** Whether the line still fires at this end. */
  fires: boolean;
  /** The direction at this end, when the planets still share a direction. */
  flow?: Flow;
"""},
                         'route': {'path': 'server/routes.ts', 'text': 'return {kp: {stability: fresh.stability}};'}}

    def check(self, text, *sources):
        return cited_relationships_present(sentence(text, *sources), self.evidence)

    def test_adjacent_field_and_unsupported_expansion_in_actual_nadi_claims(self):
        claims = [
            sentence("The `modifier` field in the `BandEdge` interface is marked as no longer set, but it's "
                     "still present in the code. This indicates a potential maintenance issue where the field "
                     "is not being used correctly or has been deprecated without proper cleanup.", 'rules'),
            sentence('The computed result includes the chart data, UTC time, Julian day, and KP (Karmic '
                     'Planets) stability metrics, which are then returned to the client.', 'route'),
            sentence('The `fires` field in the `BandEdge` interface is declared as a boolean.', 'rules')]
        paragraphs = [{'kind': 'finding', 'sentences': [claim]} for claim in claims]
        self.assertEqual(_review_indexes(paragraphs, {'version': 11}, self.evidence), (2,))
        self.assertEqual(_review_indexes(paragraphs, {'version': 10}, self.evidence), (0, 1, 2))

    def test_positive_direct_member_and_closed_scopes(self):
        self.evidence['schema'] = {'path': 'schema.ts',
                                   'text': 'interface Outer { item: { nested: number }; readonly actual?: string; }\n'
                                           'interface Other { wrong: string; }'}
        self.assertTrue(self.check('The property `actual` belongs to the `Outer` interface.', 'schema'))
        self.assertFalse(self.check('The `nested` field in interface `Outer` is public.', 'schema'))
        self.assertFalse(self.check('The `Outer` interface declares the field `wrong`.', 'schema'))
        self.assertTrue(self.check('Introduce a new `future` field in the `Outer` interface.', 'schema'))
        self.evidence['python'] = {'path': 'types.py',
                                   'text': 'class Packet:\n    value: int\nclass Other:\n    error: str\n'}
        self.assertTrue(self.check('The `Packet` class has the attribute `value`.', 'python'))
        self.assertFalse(self.check('The `Packet` class has the attribute `error`.', 'python'))

    def test_expansion_itself_must_appear_in_the_sentences_citations(self):
        self.evidence['guide'] = {'path': 'guide.md', 'text': 'The Guide to Model Context Protocol.'}
        for text in ('Uses Model Context Protocol (MCP) for messaging.',
                     'This project uses MCP (Model Context Protocol) for messaging.',
                     'The model context protocol (MCP) has a named role in this project.'):
            self.assertTrue(self.check(text, 'guide'))
            self.assertFalse(self.check(text, 'route'))
        self.assertFalse(self.check('The project uses MCP (Model Control Protocol) for messaging.', 'guide'))
        self.assertTrue(self.check('The CPU (under load) returns a different value.', 'route'))

    def test_literal_view_retains_output_values_and_drops_comments(self):
        source = {'path': 'api.py', 'text': '"""not an output"""\nreturn "actual result"  # suggested return "fake"'}
        code = code_without_comments(source)
        self.assertIn('"actual result"', code)
        self.assertNotIn('fake', code)
        self.assertNotIn('not an output', code)
