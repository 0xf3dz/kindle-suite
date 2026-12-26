import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from glossary import epub


CONTAINER = '''<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="Book/metadata/package.opf"/></rootfiles>
</container>'''
PACKAGE = '''<package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <metadata><dc:title>Sky &amp; Salt</dc:title><dc:creator>R. Lee</dc:creator><dc:creator>É. Tran</dc:creator></metadata>
  <manifest>
    <item id="last" href="end.xhtml" media-type="application/xhtml+xml"/>
    <item id="first" href="../text/one%20two.xhtml#page" media-type="application/xhtml+xml"/>
    <item id="toc" href="nav.xhtml" properties="nav" media-type="application/xhtml+xml"/>
    <item id="notes" href="notes.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine><itemref idref="toc"/><itemref idref="first"/><itemref idref="last"/>
    <itemref idref="notes" linear="no"/></spine>
</package>'''


def candidate(term, *aliases):
    return {'term': term, 'aliases': list(aliases)}


def definition(term, meaning, evidence):
    return {'term': term, 'definition': meaning, 'category': 'place', 'evidence': evidence}


class GlossaryEPUB(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'book.epub'

    def book(self, first, last='', package=PACKAGE):
        with ZipFile(self.path, 'w', compression=ZIP_DEFLATED) as z:
            z.writestr('META-INF/container.xml', CONTAINER)
            z.writestr('Book/metadata/package.opf', package)
            z.writestr('Book/metadata/end.xhtml', f'<html><body>{last}</body></html>'.encode('utf-16'))
            z.writestr('Book/text/one two.xhtml', f'''<!DOCTYPE html><html>
                <head><title>Index</title></head><body><script>Secret</script><style>White</style>
                <nav>Index</nav>{first}</body></html>''')
            z.writestr('Book/metadata/nav.xhtml', '<html><body>Index</body></html>')
            z.writestr('Book/metadata/notes.xhtml', '<html><body>Secret</body></html>')
            z.writestr('omitted.xhtml', '<html><body>Secret</body></html>')

    def generate(self, *replies, cache=None):
        answers = iter(replies)
        self.inputs = []

        def complete(prompt):
            self.inputs.append(json.loads(prompt.rsplit('\n', 1)[1]))
            reply = next(answers)
            if isinstance(reply, Exception):
                raise reply
            return reply if isinstance(reply, str) else json.dumps({'entries': reply})

        return epub.build(self.path, complete, cache=cache)

    def test_spine_metadata_literal_evidence_and_first_sentence_only(self):
        self.book('<p>A pilot landed in Br<em>ine</em>&nbsp;Bay.</p><p>The bay vanished.</p>',
                  '<p>Brine Bay, or the Bay, was a trap.</p>')
        seed = self.generate(
            [candidate('“Brine Bay,”', 'the Bay', 'Neverland'), candidate('Index'), candidate('Secret')],
            [definition('Brine Bay', 'A landing site.', 'landed in Brine Bay.')],
        )
        self.assertEqual(self.inputs[0], 'A pilot landed in Brine Bay.\nThe bay vanished.\nBrine Bay, or the Bay, was a trap.')
        self.assertEqual(self.inputs[1], [{'term': 'Brine Bay', 'context': 'A pilot landed in Brine Bay.'}])
        self.assertEqual(seed, {
            'book': hashlib.sha256(self.path.read_bytes()).hexdigest(), 'title': 'Sky & Salt',
            'author': 'R. Lee, É. Tran', 'entries': [{'term': 'Brine Bay', 'aliases': ['the Bay'],
                                                     'definition': 'A landing site.', 'category': 'place'}],
        })

    def test_case_whole_words_and_conflicting_aliases(self):
        self.book('Case, case, ICE, ice and Castor. The Ca, Case’s and Cas were here.')
        seed = self.generate([
            candidate('Case', 'case', 'Ca', 'Case’s', 'Cas'), candidate('Case', 'Case’s'),
            candidate('Castor', 'Ca', 'Case'), candidate('Cas'), candidate('ICE', 'ice'),
            candidate('Cast'), candidate('Tor'), candidate('CASE'),
        ], [definition(t, meaning, t) for t, meaning in [
            ('Cas', 'A separate name.'), ('Castor', 'A town.'), ('Case', 'A name.'), ('ICE', 'A code.'),
        ]])
        self.assertEqual([(e['term'], e['aliases']) for e in seed['entries']],
                         [('Case', ['Case’s']), ('ICE', []), ('Castor', []), ('Cas', [])])
        self.assertEqual(seed['entries'][0]['definition'], 'A name.')

    def test_explicit_case_variants_keep_their_own_definitions_across_batches(self):
        self.book('ICE. ice.')
        with patch.object(epub, '_DEFINITION_BATCH', 1):
            seed = self.generate(
                [candidate('ICE', 'ice'), candidate('ice', 'ICE')],
                [definition('ICE', 'A station.', 'ICE.')],
                [definition('ice', 'Frozen water.', 'ice.')],
            )
        self.assertEqual([(e['term'], e['definition'], e['aliases']) for e in seed['entries']],
                         [('ICE', 'A station.', []), ('ice', 'Frozen water.', [])])

    def test_first_mention_precedes_discovery_and_later_alias_expansion(self):
        self.book('Nok was a port. ' + 'wind ' * 22, 'Nok was also called Nokka.')
        with patch.object(epub, '_CHUNK', 120):
            seed = self.generate([], [candidate('Nokka', 'Nok')], [definition('Nok', 'A port.', 'Nok was a port.')])
        self.assertEqual(self.inputs[-1], [{'term': 'Nok', 'context': 'Nok was a port.'}])
        self.assertEqual(seed['entries'][0]['aliases'], ['Nokka'])

    def test_batch_overlap_preserves_split_phrase_and_rejects_substring_at_edge(self):
        self.book('wind ' * 19 + 'Cloud Sea welcomes you.')
        with patch.object(epub, '_CHUNK', 100):
            seed = self.generate([], [candidate('Cloud Sea'), candidate('loud')],
                                 [definition('Cloud Sea', 'A destination.', 'Cloud Sea welcomes you.')])
        self.assertIn('Cloud Sea', self.inputs[1])
        self.assertEqual([e['term'] for e in seed['entries']], ['Cloud Sea'])

    def test_retry_only_omitted_and_ungrounded_terms_in_their_original_contexts(self):
        self.book('Frost was a port. Reef was an island. Ash was a hill.')
        seed = self.generate(
            [candidate('Frost'), candidate('Reef'), candidate('Ash')],
            [definition('Frost', 'A port.', 'Frost was a port'), definition('Reef', 'Bad.', 'Reef sank')],
            [definition('Ash', 'A hill.', 'Ash was a hill'), definition('Reef', 'An island.', 'Reef was an island')],
        )
        self.assertEqual(self.inputs[2], self.inputs[1][1:])
        self.assertEqual([e['definition'] for e in seed['entries']], ['A port.', 'An island.', 'A hill.'])

    def test_unrelated_names_do_not_reveal_identities_or_repeat_discovery(self):
        self.book('Chatsubo was a bar. The Chat. A stranger named River.')
        cache = self.path.parent / 'cache'
        seed = self.generate([candidate('Chatsubo', 'Chat', 'River', 'Missing')],
                             [definition('Chatsubo', 'A bar.', 'Chatsubo was a bar')], cache=cache)
        self.assertEqual(seed['entries'][0]['aliases'], ['Chat'])
        self.assertEqual(self.generate(cache=cache), seed)

    def test_cache_resumes_after_interruption_without_saving_prompts(self):
        self.book('A secret preface. Frost was a port. Reef was an island.')
        cache = self.path.parent / 'cache'
        frost = definition('Frost', 'A port.', 'Frost was a port')
        reef = definition('Reef', 'An island.', 'Reef was an island')
        with patch.object(epub, '_DEFINITION_BATCH', 1):
            with self.assertRaises(TimeoutError):
                self.generate([candidate('Frost'), candidate('Reef')], [frost], TimeoutError(), cache=cache)
            seed = self.generate([reef], cache=cache)
            self.assertEqual([e['definition'] for e in seed['entries']], ['A port.', 'An island.'])
            self.assertEqual(self.inputs[0][0]['term'], 'Reef')
            self.assertEqual(self.generate(cache=cache), seed)
            for path in cache.iterdir():
                self.assertRegex(path.name, r'^[a-f0-9]{64}[.]json$')
                self.assertNotIn('secret preface', path.read_text(encoding='utf-8'))
            self.book('Frost was a city.')
            updated = self.generate([candidate('Frost')], [definition('Frost', 'A city.', 'Frost was a city')],
                                    cache=cache)
            self.assertEqual(updated['entries'][0]['definition'], 'A city.')

    def test_invalid_batches_never_poison_cache(self):
        self.book('Frost was a port.')
        cache = self.path.parent / 'cache'
        with self.assertRaises(ValueError):
            self.generate([candidate('Ghost')], cache=cache)
        with self.assertRaises(ValueError):
            self.generate([candidate('Frost')], [definition('Frost', 'Bad.', 'Frost sank')], [], cache=cache)
        seed = self.generate([definition('Frost', 'A port.', 'Frost was a port')], cache=cache)
        self.assertEqual(seed['entries'][0]['definition'], 'A port.')

    def test_refuses_unusable_or_unsupported_model_output(self):
        self.book('Aster is a port. Aster burns.')
        good = [candidate('Aster')]
        answer = definition('Aster', 'A port.', 'Aster is a port.')
        for replies in [
            ('not JSON',), ('[]',), ([],), ([candidate('Ast')],), ([candidate('Ghost')],),
            ([{'term': 'Aster', 'aliases': 'Star'}],), (good, [], []), (good, [answer, answer]),
            (good, [dict(answer, definition=' ')]), (good, [dict(answer, category=1)]),
            (good, [dict(answer, term='Other')]), (good, [], [dict(answer, evidence='Aster burns.')]),
            (good, [], [dict(answer, evidence='a port')]), (good, [dict(answer, definition='a' * 351)]),
        ]:
            with self.subTest(replies=replies), self.assertRaises(ValueError):
                self.generate(*replies)

    def test_invalid_or_excessive_epub_rejected_before_completion(self):
        for package in [
            '<package>', '<!DOCTYPE package [<!ENTITY x "bad">]>' + PACKAGE,
            PACKAGE.replace('end.xhtml', 'https://example.org/remote'),
            PACKAGE.replace('end.xhtml', '%2e%2e/../../outside.xhtml'),
            PACKAGE.replace('idref="last"', 'idref="missing"'),
        ]:
            with self.subTest(package=package), self.assertRaises(ValueError):
                self.book('Text.', package=package)
                epub.build(self.path, self.fail)
        self.book('')
        with self.assertRaises(ValueError):
            epub.build(self.path, self.fail)
        self.book('x' * 4000)
        for key, value in [('_MEMBER_BYTES', 2000), ('_TOTAL_BYTES', 4500), ('_CHUNK', 1)]:
            with self.subTest(key=key), patch.object(epub, key, value), self.assertRaises(ValueError):
                epub.build(self.path, self.fail)
