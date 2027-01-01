"""Sounds as the game's AudioClips.

The player opens a clip as an FSB5 bank and, when it is none, lets FMOD find out what it is: WAV, Ogg
Vorbis and MP3 work as they are (LoadFMODSound asks twice, first for FMOD_SOUND_TYPE_FSB). Plain 16 bit
WAV is written as the bank Unity itself makes for uncompressed clips. The numbers of a clip come
from the sound, never from the Mod's own clip, which often still describes the game's."""
import hashlib
import re
import struct
from dataclasses import dataclass

import fsb5

EXTENSIONS = ('.wav', '.ogg', '.mp3', '.fsb')
PCM16 = 2
DECOMPRESSED, STREAMED = 0, 2
UNCOMPRESSED, VORBIS, MP3 = 0, 1, 3
# Longer sounds are streamed, as the game does with its music.
LONG = 20.0


@dataclass
class Clip:
    extension: str
    frequency: int
    channels: int
    bits: int
    samples: int

    @property
    def seconds(self):
        return self.samples / self.frequency if self.frequency else 0.0


def sniff(data):
    head = bytes(data[:12])
    if head[:4] == b'RIFF' and head[8:12] == b'WAVE':
        return '.wav'
    if head[:4] == b'OggS':
        return '.ogg'
    if head[:4] == b'FSB5':
        return '.fsb'
    if head[:3] == b'ID3' or (len(head) > 3 and _mp3_frame(head[:4])):
        return '.mp3'
    return None


def _chunks(data):
    at = 12
    while at + 8 <= len(data):
        size, = struct.unpack_from('<I', data, at + 4)
        # A size of the whole file or none is what streaming writers leave behind.
        if data[at:at + 4] == b'data' and not size:
            size = len(data)
        yield data[at:at + 4], at + 8, min(size, len(data) - at - 8)
        at += 8 + size + (size & 1)


def _wav(data):
    form = None
    for name, start, size in _chunks(data):
        if name == b'fmt ' and size >= 16:
            form = struct.unpack_from('<HHIIHH', data, start)
            if form[0] == 0xFFFE and size >= 26:
                form = (struct.unpack_from('<H', data, start + 24)[0], *form[1:])
        elif name == b'data' and form:
            return form, start, size
    raise ValueError('WAV file without sound')


MP3_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}
MP3_BITS = {3: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320), 2: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)}


def _mp3_frame(head):
    """(rate, channels, samples, bytes) of a layer 3 frame, or None."""
    if head[0] != 0xFF or head[1] & 0xE0 != 0xE0:
        return None
    version, layer = head[1] >> 3 & 3, head[1] >> 1 & 3
    bits, rate = head[2] >> 4, head[2] >> 2 & 3
    if version == 1 or layer != 1 or bits in (0, 15) or rate == 3:
        return None
    frequency, samples = MP3_RATES[version][rate], 1152 if version == 3 else 576
    size = samples // 8 * MP3_BITS[3 if version == 3 else 2][bits] * 1000 // frequency + (head[2] >> 1 & 1)
    return frequency, 1 if head[3] >> 6 == 3 else 2, samples, size


def _mp3(data):
    at = 0
    if data[:3] == b'ID3':
        at = 10 + sum((byte & 0x7F) << shift for byte, shift in zip(data[6:10], (21, 14, 7, 0)))
    found = None
    total = 0
    while at + 4 <= len(data):
        frame = _mp3_frame(data[at:at + 4])
        if frame is None:
            if found:
                break
            at = data.find(b'\xff', at + 1)
            if at < 0:
                break
            continue
        found = found or frame
        total += frame[2]
        at += frame[3]
    if not found:
        raise ValueError('MP3 file without sound')
    return Clip('.mp3', found[0], found[1], 16, total)


def _ogg(data):
    at = data.find(b'\x01vorbis', 0, 512)
    if at < 0:
        raise ValueError('Ogg file without Vorbis sound')
    channels, frequency = struct.unpack_from('<BI', data, at + 11)
    last = data.rfind(b'OggS')
    samples, = struct.unpack_from('<q', data, last + 6)
    return Clip('.ogg', frequency, channels, 16, max(0, samples))


def describe(data):
    kind = sniff(data)
    if kind == '.wav':
        (_, channels, frequency, _, block, bits), _, size = _wav(data)
        if not channels or not frequency or not block:
            raise ValueError('Invalid WAV format')
        return Clip(kind, frequency, channels, bits, size // block)
    if kind == '.ogg':
        return _ogg(data)
    if kind == '.mp3':
        return _mp3(data)
    if kind == '.fsb':
        sound = fsb5.read_bank(data)
        return Clip(kind, sound.frequency, sound.channels, 16, sound.samples)
    raise ValueError('Unknown sound format')


def bank(samples, frequency, channels):
    """An FSB5 bank with one uncompressed 16 bit sound."""
    count = len(samples) // (2 * channels)
    extra = []
    if channels > 2:
        extra.append((1, bytes([channels])))
    known = frequency in fsb5.FREQUENCIES
    if not known:
        extra.append((2, struct.pack('<I', frequency)))
    head = int(bool(extra)) | (fsb5.FREQUENCIES.index(frequency) if known else 9) << 1 | int(channels == 2) << 5 | count << 34
    header = struct.pack('<Q', head)
    for index, (kind, body) in enumerate(extra):
        header += struct.pack('<I', int(index < len(extra) - 1) | len(body) << 1 | kind << 25) + body
    # As in the game's own banks the sound starts at a multiple of 32 bytes, 60 of which are the bank's header.
    header += bytes(-(60 + len(header)) % 32)
    samples = samples[:count * 2 * channels]
    samples = samples.ljust(-(-len(samples) // 32) * 32, b'\0')
    return (b'FSB5' + struct.pack('<6I', 1, 1, len(header), 0, len(samples), PCM16) + bytes(8)
            + hashlib.md5(samples).digest() + bytes(8) + header + samples)


def wav(samples, frequency, channels):
    return (b'RIFF' + struct.pack('<I', 36 + len(samples)) + b'WAVEfmt ' + struct.pack('<IHHIIHH', 16, 1, channels, frequency, frequency * channels * 2, channels * 2, 16)
            + b'data' + struct.pack('<I', len(samples)) + samples)


def wav_from_fsb(data):
    """An uncompressed bank as a WAV file, or None for another codec."""
    sound = fsb5.read_bank(data)
    return wav(sound.data[:sound.samples * 2 * sound.channels], sound.frequency, sound.channels) if sound.codec == PCM16 else None


def for_game(data):
    """(bytes of the clip, its description)."""
    clip = describe(data)
    if clip.extension == '.wav':
        form, start, size = _wav(data)
        if form[0] == 1 and clip.bits == 16 and clip.channels <= 8:
            return bank(bytes(data[start:start + size]), clip.frequency, clip.channels), clip
    return bytes(data), clip


def write(sound, data, streams):
    """Gives an AudioClip a new sound. The object is complete when the streams are finished."""
    data, clip = for_game(data)
    sound.m_Channels, sound.m_Frequency, sound.m_BitsPerSample = clip.channels, clip.frequency, clip.bits
    sound.m_Length = clip.seconds
    sound.m_LoadType = STREAMED if clip.seconds > LONG else DECOMPRESSED
    # A bank says what is in it: numbers below 6 are uncompressed samples, 11 is MP3.
    codec = struct.unpack_from('<I', data, 24)[0] if clip.extension == '.fsb' else None
    sound.m_CompressionFormat = (UNCOMPRESSED if clip.extension == '.wav' or codec is not None and codec < 6
                                 else MP3 if clip.extension == '.mp3' or codec == 11 else VORBIS)
    sound.m_SubsoundIndex = 0
    place = sound.m_Resource

    def placed(offset):
        place.m_Offset, place.m_Size = offset, len(data)
        sound.save()
    streams.replace(place.m_Source, place.m_Offset, place.m_Size, data, placed)
    return data


# Voices of one operator lie under the same name in a folder for each language.
VOICES = re.compile(r'audio/sound_beta_2/(voice(?:_[a-z]+)?)/([^/]+\.ab)', re.I)


def stem(target):
    """What a clip's name is compared by: the extension says only how the file is written."""
    name = target.casefold()
    return next((name.removesuffix(end) for end in EXTENSIONS if name.endswith(end)), name)
