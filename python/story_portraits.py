"""Portrait names used by both the lightweight roster and the story reader."""
import re

CHARACTER = re.compile(r'^(?:avg(?:new)?_(?:char_)?|char_)(\d+_[a-z0-9]+)(?:_|$)')

# Historical AVG identities differ from the operator table. Aliases only label a
# character; they must never merge the sets of scripts using two distinct outfits.
ALIASES = {
    '003_kaltsn07': '003_kalts', '003_kaltsn08': '003_kalts', '003_kaltsn09': '003_kalts',
    '007_closre': '4228_closur', '017_homura': '017_huang', '112_seige': '112_siege',
    '150_snakekiller': '150_snakek', '194_rosali': '194_leto', '240_vanilla': '240_wyvern',
    '242_mayer': '242_otter', '249_muesys': '249_mlyss', '254_shamare': '254_vodfox',
    '259_jessica': '235_jesica', '271_arene': '271_spikes', '274_astesia': '274_astesi',
    '277_shaw': '277_sqrrel', '298_sussu': '298_susuro', '304_hvrain': '304_zebra',
    '336_scene': '336_folivo', '343_tsukinogi': '343_tknogi', '421_laplum': '421_crow',
    '426_carnli': '426_billro', '437_mizukisummer': '437_mizuki', '440_pinecone': '440_pinecn',
    '474_gladiia': '474_glady', '482_pallas': '485_pallas', '496_wdmane': '496_wildmn',
    '502_yato': '502_nblade', '1011_purgatory': '1011_lava2', '1012_skadisp': '1012_skadi2',
    '1013_spchen': '1013_chen2', '1049_catap2a': '1049_catap2', '1502_crowns': '1502_crosly',
    '1504_cqbw': '113_cqbw', '4091_ulika2': '4091_ulika',
}


def operator_id(stem):
    match = CHARACTER.match(stem)
    return 'char_' + ALIASES.get(match[1], match[1]) if match else None
