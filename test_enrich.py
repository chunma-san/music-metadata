import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest


class MetadataTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('enrich', Path(__file__).with_name('enrich.py'))
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def test_explicit_artist_title_name(self):
        self.assertEqual(self.module.name_identity('01 - Artist - Song(MP3_320K).mp3'), ('Artist', 'Song'))

    def test_ambiguous_filename_does_not_invent_artist(self):
        self.assertEqual(self.module.name_identity('mystery recording.mp3'), ('', ''))

    def test_artwork_requires_exact_identity_and_duration(self):
        candidate = {'artist': 'Artist', 'title': 'Song', 'duration': 180}
        self.assertTrue(self.module.exact_match(candidate, 'Artist', 'Song', 181))
        self.assertFalse(self.module.exact_match(candidate, 'Other Artist', 'Song', 181))
        self.assertFalse(self.module.exact_match(candidate, 'Artist', 'Song (Remix)', 181))
        self.assertFalse(self.module.exact_match(candidate, 'Artist', 'Song', 195))

    def test_artwork_cache_does_not_cross_recording_durations(self):
        self.assertNotEqual(self.module.cover_key('Artist', 'Song', 180), self.module.cover_key('Artist', 'Song', 200))

    def test_ambiguous_source_artwork_is_not_selected(self):
        candidates = [{'id': 'first', 'artist': 'Artist', 'title': 'Song', 'duration': 180},
                      {'id': 'second', 'artist': 'Artist', 'title': 'Song', 'duration': 181}]
        self.assertIsNone(self.module.unique_match(candidates, 'Artist', 'Song', 180))

    def test_tags_are_filled_once_and_existing_identity_is_preserved(self):
        import mutagen
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / 'Artist - Song.mp3'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=frequency=440:duration=0.1',str(file)], check=True)
            self.module.BACKUP = Path(tmp) / 'backups'
            self.module.BASE = Path(tmp) / 'state'
            self.assertTrue(self.module.enrich(file))
            audio = mutagen.File(file, easy=True)
            self.assertEqual(audio['artist'], ['Artist'])
            self.assertEqual(audio['title'], ['Song'])
            self.assertFalse(self.module.enrich(file, artist='Wrong', title='Wrong'))
            self.assertEqual(mutagen.File(file,easy=True)['artist'], ['Artist'])
            self.assertEqual(len(list(self.module.BACKUP.glob('*.json'))), 1)

    def test_existing_cover_is_not_replaced(self):
        from mutagen.id3 import ID3, APIC
        import mutagen
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / 'Artist - Song.mp3'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=frequency=440:duration=0.1',str(file)], check=True)
            raw = mutagen.File(file)
            raw.tags.add(APIC(mime='image/jpeg', type=3, data=b'original artwork'))
            raw.save()
            cover = Path(tmp) / 'new.jpg'
            cover.write_bytes(b'\xff\xd8\xffnew artwork')
            self.module.BASE = Path(tmp) / 'state'
            self.module.BACKUP = Path(tmp) / 'backups'
            self.module.enrich(file, cover=cover)
            self.assertEqual(ID3(file).getall('APIC')[0].data, b'original artwork')


if __name__ == '__main__':
    unittest.main()
