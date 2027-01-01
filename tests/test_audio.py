"""Sounds in the forms Mods bring them, as the game's clips."""
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import audio
import fsb5


class Sounds(unittest.TestCase):
    samples = b''.join(struct.pack('<h', value * 37 % 20000 - 10000) for value in range(4800))

    def test_plain_wav_becomes_a_bank_with_the_same_samples(self):
        for frequency, channels in ((48000, 1), (44100, 2), (37800, 2), (32000, 1)):
            wave = audio.wav(self.samples, frequency, channels)
            bank, clip = audio.for_game(wave)
            sound = fsb5.read_bank(bank)
            self.assertEqual((sound.codec, sound.frequency, sound.channels, sound.samples), (audio.PCM16, frequency, channels, 4800 // channels))
            self.assertEqual(audio.wav_from_fsb(bank), wave)
            self.assertEqual((60 + struct.unpack_from('<I', bank, 12)[0]) % 32, 0)
            self.assertAlmostEqual(clip.seconds, 4800 / channels / frequency)

    def test_other_forms_stay_as_they_are_and_describe_themselves(self):
        floats = (b'RIFF' + struct.pack('<I', 0) + b'WAVEfmt ' + struct.pack('<IHHIIHH', 16, 3, 2, 48000, 384000, 8, 32) + b'data' + struct.pack('<I', 0xFFFFFFFF) + bytes(800))
        self.assertEqual(audio.for_game(floats), (floats, audio.Clip('.wav', 48000, 2, 32, 100)))
        self.assertEqual(audio.describe(floats.replace(b'\xff' * 4, bytes(4))).samples, 100)
        # 128 kbit/s, 44.1 kHz, stereo: a frame has 417 bytes and 1152 samples.
        mp3 = b'ID3\x04\0\0\0\0\0\x05' + bytes(5) + (b'\xff\xfb\x90\x00' + bytes(413)) * 3
        self.assertEqual(audio.for_game(mp3), (mp3, audio.Clip('.mp3', 44100, 2, 16, 3456)))
        ogg = b'OggS' + bytes(24) + b'\x01vorbis' + struct.pack('<IBI', 0, 1, 22050) + bytes(13) + b'OggS\0\x04' + struct.pack('<q', 44100) + bytes(13)
        self.assertEqual(audio.for_game(ogg), (ogg, audio.Clip('.ogg', 22050, 1, 16, 44100)))
        for broken in (b'', b'RIFF\0\0\0\0WAVE', b'MZ' + bytes(40)):
            with self.assertRaises(ValueError):
                audio.for_game(broken)

    def test_a_clip_names_what_its_bank_holds(self):
        from types import SimpleNamespace
        uncompressed = audio.bank(self.samples, 44100, 1)
        for codec, expected in ((2, audio.UNCOMPRESSED), (11, audio.MP3), (15, audio.VORBIS)):
            bank = uncompressed[:24] + struct.pack('<I', codec) + uncompressed[28:]
            sound = SimpleNamespace(m_Resource=SimpleNamespace(m_Source='', m_Offset=0, m_Size=0))
            audio.write(sound, bank, SimpleNamespace(replace=lambda *_: None))
            self.assertEqual((sound.m_CompressionFormat, sound.m_Frequency), (expected, 44100))


if __name__ == '__main__':
    unittest.main()
