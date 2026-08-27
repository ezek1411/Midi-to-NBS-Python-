#!/usr/bin/env python3
"""
midi_to_nbs.py — Convertisseur MIDI -> Note Block Studio (.nbs)

Aucune dependance externe (pas de mido) : parseur MIDI et writer NBS
ecrits a la main. Compatible Python 3.7+.

Usage :
    python3 midi_to_nbs.py entree.mid sortie.nbs [--tps 20] [--map "0:harp,1:guitar"]

    --tps N        Ticks NBS par seconde (resolution de lecture). Defaut : 20.
    --map "i:instr,..."
                   Force l'instrument NBS pour la piste MIDI i (0-indexee).
                   Sinon l'instrument est devine depuis le programme GM
                   (patch) de la piste, ou depuis le mapping percussions
                   si la piste est sur le canal 10 (batterie).
    --list-tracks  Affiche les pistes du MIDI (instrument devine, plage de
                   notes, nombre de notes) sans rien convertir.

Instruments NBS disponibles (nom -> id) :
    harp(piano), bass, bassdrum, snare, click, guitar, flute, bell,
    chime, xylophone, iron_xylophone, cow_bell, didgeridoo, bit, banjo, pling
"""

import sys
import struct
import argparse
from collections import defaultdict

# --------------------------------------------------------------------------
# Table des instruments NBS (vanilla, 16 premiers slots)
# --------------------------------------------------------------------------
NBS_INSTRUMENTS = [
    "harp", "bass", "bassdrum", "snare", "click", "guitar", "flute", "bell",
    "chime", "xylophone", "iron_xylophone", "cow_bell", "didgeridoo", "bit",
    "banjo", "pling",
]
NAME_TO_ID = {name: i for i, name in enumerate(NBS_INSTRUMENTS)}

# Heuristique General MIDI (programme -> instrument NBS) par blocs de patchs
GM_PROGRAM_MAP = [
    (0, 8, "harp"),        # pianos
    (8, 16, "bell"),       # jeux chromatiques / percus a clavier
    (16, 24, "harp"),      # orgues
    (24, 32, "guitar"),    # guitares
    (32, 40, "bass"),      # basses
    (40, 48, "harp"),      # cordes (violon, alto, cello...)
    (48, 56, "harp"),      # ensembles de cordes / choeurs
    (56, 64, "didgeridoo"),# cuivres
    (64, 72, "bit"),       # anches (sax...)
    (72, 80, "flute"),     # flutes
    (80, 88, "bit"),       # leads synthe
    (88, 96, "chime"),     # pads synthe
    (96, 104, "chime"),    # effets synthe
    (104, 112, "banjo"),   # ethnique (banjo, koto, sitar...)
    (112, 120, "cow_bell"),# percussif
    (120, 128, "click"),   # effets sonores
]

# Mapping percussions (canal 10 General MIDI, notes 35-81) -> instrument NBS
DRUM_MAP = {
    35: "bassdrum", 36: "bassdrum",             # grosses caisses
    38: "snare", 40: "snare", 37: "snare",       # caisses claires
    42: "click", 44: "click", 46: "click",       # charleys
    41: "bassdrum", 43: "bassdrum", 45: "bass", 47: "bass", 48: "bass", 50: "bass",  # toms
    49: "cow_bell", 51: "cow_bell", 52: "cow_bell", 53: "cow_bell",
    55: "cow_bell", 57: "cow_bell", 59: "cow_bell",  # cymbales
    56: "bell",  # cowbell midi
    54: "click", 70: "click",  # tambourin/shaker
    39: "click",  # hand clap
}
DRUM_KEY = {  # pitch NBS (0-87) par defaut pour les percussions, F#4-ish = 45
    "bassdrum": 6, "snare": 45, "click": 45, "bass": 30, "cow_bell": 45, "bell": 55,
}

def gm_to_nbs(program):
    for lo, hi, name in GM_PROGRAM_MAP:
        if lo <= program < hi:
            return name
    return "harp"


# --------------------------------------------------------------------------
# Parseur MIDI minimal (SMF type 0/1)
# --------------------------------------------------------------------------
class MidiEvent:
    __slots__ = ("tick", "type", "channel", "data1", "data2")
    def __init__(self, tick, type_, channel, data1, data2=0):
        self.tick, self.type, self.channel, self.data1, self.data2 = tick, type_, channel, data1, data2


class MidiTrack:
    def __init__(self, index):
        self.index = index
        self.name = ""
        self.events = []          # MidiEvent list, tick order
        self.program_counts = defaultdict(int)  # program -> occurrences
        self.channels = set()

    @property
    def main_channel(self):
        return max(self.channels) if self.channels else 0

    @property
    def main_program(self):
        if not self.program_counts:
            return 0
        return max(self.program_counts.items(), key=lambda kv: kv[1])[0]

    @property
    def note_count(self):
        return sum(1 for e in self.events if e.type == "on")

    @property
    def note_range(self):
        notes = [e.data1 for e in self.events if e.type == "on"]
        return (min(notes), max(notes)) if notes else (None, None)


def read_var_len(data, pos):
    value = 0
    while True:
        b = data[pos]; pos += 1
        value = (value << 7) | (b & 0x7F)
        if not (b & 0x80):
            break
    return value, pos


def parse_midi(path):
    with open(path, "rb") as f:
        data = f.read()

    pos = 0
    if data[0:4] != b"MThd":
        raise ValueError("Fichier MIDI invalide (en-tete MThd manquant)")
    header_len = struct.unpack(">I", data[4:8])[0]
    fmt, ntrks, division = struct.unpack(">HHH", data[8:8 + header_len])
    pos = 8 + header_len

    if division & 0x8000:
        raise ValueError("Format SMPTE (timecode) non supporte, seul le PPQ (ticks/noire) l'est")
    ticks_per_quarter = division

    tracks = []
    tempo_changes = [(0, 500000)]  # (tick, microsecondes par noire) — 500000 = 120 BPM par defaut

    for ti in range(ntrks):
        if data[pos:pos + 4] != b"MTrk":
            raise ValueError(f"Chunk MTrk attendu a l'offset {pos}")
        chunk_len = struct.unpack(">I", data[pos + 4:pos + 8])[0]
        chunk_end = pos + 8 + chunk_len
        p = pos + 8

        track = MidiTrack(ti)
        tick = 0
        running_status = None
        active_notes = {}  # (channel, note) -> tick_on (pour associer note_on/note_off)

        while p < chunk_end:
            delta, p = read_var_len(data, p)
            tick += delta
            status = data[p]
            if status < 0x80:
                # running status : reutilise le dernier statut, l'octet courant est deja une donnee
                if running_status is None:
                    raise ValueError("Running status invalide (aucun statut precedent)")
                status = running_status
            else:
                p += 1
                running_status = status if status < 0xF0 else running_status

            hi = status & 0xF0
            channel = status & 0x0F

            if status == 0xFF:  # meta event
                meta_type = data[p]; p += 1
                length, p = read_var_len(data, p)
                payload = data[p:p + length]; p += length
                if meta_type == 0x51 and length == 3:  # Set Tempo
                    us = (payload[0] << 16) | (payload[1] << 8) | payload[2]
                    tempo_changes.append((tick, us))
                elif meta_type in (0x03, 0x04) and not track.name:  # Track/Instrument Name
                    try:
                        track.name = payload.decode("latin-1").strip()
                    except Exception:
                        pass
                elif meta_type == 0x2F:  # End of Track
                    pass
            elif status in (0xF0, 0xF7):  # sysex
                length, p = read_var_len(data, p)
                p += length
            elif hi == 0x90:  # Note On
                note, vel = data[p], data[p + 1]; p += 2
                track.channels.add(channel)
                if vel == 0:
                    key = (channel, note)
                    if key in active_notes:
                        del active_notes[key]
                else:
                    active_notes[(channel, note)] = tick
                    track.events.append(MidiEvent(tick, "on", channel, note, vel))
            elif hi == 0x80:  # Note Off
                note, vel = data[p], data[p + 1]; p += 2
                active_notes.pop((channel, note), None)
            elif hi == 0xA0:  # Poly aftertouch
                p += 2
            elif hi == 0xB0:  # Control change
                p += 2
            elif hi == 0xC0:  # Program change
                program = data[p]; p += 1
                track.program_counts[program] += 1
                track.channels.add(channel)
            elif hi == 0xD0:  # Channel aftertouch
                p += 1
            elif hi == 0xE0:  # Pitch bend
                p += 2
            else:
                raise ValueError(f"Octet de statut MIDI inconnu 0x{status:02X} a l'offset {p}")

        tracks.append(track)
        pos = chunk_end

    tempo_changes.sort(key=lambda t: t[0])
    return tracks, ticks_per_quarter, tempo_changes


def midi_tick_to_seconds(tick, ticks_per_quarter, tempo_changes):
    """Convertit un tick MIDI absolu en secondes, en tenant compte des changements de tempo."""
    seconds = 0.0
    last_tick, last_us = 0, tempo_changes[0][1]
    for change_tick, us in tempo_changes:
        if change_tick >= tick:
            break
        seconds += (change_tick - last_tick) * (last_us / 1_000_000.0) / ticks_per_quarter
        last_tick, last_us = change_tick, us
    seconds += (tick - last_tick) * (last_us / 1_000_000.0) / ticks_per_quarter
    return seconds


# --------------------------------------------------------------------------
# Writer NBS (spec Open Note Block Studio, version 5)
# --------------------------------------------------------------------------
class NbsWriter:
    def __init__(self):
        self.buf = bytearray()

    def i8(self, v):
        self.buf += struct.pack("<b", v)
    def u8(self, v):
        self.buf += struct.pack("<B", v)
    def i16(self, v):
        self.buf += struct.pack("<h", v)
    def i32(self, v):
        self.buf += struct.pack("<i", v)
    def string(self, s):
        # OpenNBS (et pynbs) encodent/decodent les chaines en cp1252
        raw = s.encode("cp1252", errors="replace")
        self.i32(len(raw))
        self.buf += raw


def build_nbs(notes, layer_count, song_name, song_origin, tps):
    """
    notes: liste de dicts {tick, layer, instrument(0-15), key(0-87), velocity, panning, pitch}
    layer_count: nombre total de layers (pistes/voix)
    """
    w = NbsWriter()

    # --- Header ---
    w.i16(0)                          # marqueur nouveau format
    w.i8(5)                           # version NBS
    w.u8(16)                          # nb d'instruments vanilla
    song_length = (max((n["tick"] for n in notes), default=0)) + 1
    w.i16(song_length)
    w.i16(layer_count)                # nombre de layers (lu tel quel par les parseurs)
    w.string(song_name)
    w.string("")                      # auteur
    w.string("")                      # auteur original
    w.string("Converti automatiquement depuis MIDI")
    w.i16(int(round(tps * 100)))      # tempo (centiemes de tick/seconde)
    w.i8(0)                           # auto-save off
    w.i8(10)                          # duree auto-save (min)
    w.i8(4)                           # signature rythmique (X/4)
    w.i32(0)                          # minutes passees
    w.i32(0)                          # clics gauche
    w.i32(0)                          # clics droit
    w.i32(len(notes))                 # blocs ajoutes
    w.i32(0)                          # blocs retires
    w.string(song_origin)             # nom du fichier MIDI d'origine
    w.i8(0)                           # boucle off
    w.i8(0)                           # nb de boucles max
    w.i16(0)                          # tick de depart de boucle

    # --- Note blocks ---
    by_tick = defaultdict(list)
    for n in notes:
        by_tick[n["tick"]].append(n)

    last_tick = -1
    for tick in sorted(by_tick.keys()):
        w.i16(tick - last_tick)
        last_tick = tick
        last_layer = -1
        for n in sorted(by_tick[tick], key=lambda n: n["layer"]):
            w.i16(n["layer"] - last_layer)
            last_layer = n["layer"]
            w.u8(n["instrument"])
            w.u8(n["key"])
            w.u8(n.get("velocity", 100))
            w.u8(n.get("panning", 0) + 100)  # stocke en octet non-signe, 100 = centre
            w.i16(n.get("pitch", 0))
        w.i16(0)  # fin des notes de ce tick
    w.i16(0)  # fin de la section note blocks

    # --- Layers ---
    for i in range(layer_count):
        w.string(f"Piste {i + 1}")
        w.i8(0)     # non verrouille
        w.u8(100)   # volume
        w.u8(100)   # stereo (centre)

    # --- Custom instruments ---
    w.u8(0)  # aucun instrument personnalise

    return bytes(w.buf)


# --------------------------------------------------------------------------
# Conversion haut niveau : MIDI parse -> notes NBS avec allocation de layers
# --------------------------------------------------------------------------
def convert(path_in, tps=20.0, forced_map=None, verbose=True):
    tracks, tpq, tempo_changes = parse_midi(path_in)
    forced_map = forced_map or {}

    notes = []
    layer_cursor = 0

    for track in tracks:
        note_events = [e for e in track.events if e.type == "on"]
        if not note_events:
            continue

        is_drum_track = track.main_channel == 9  # canal 10 (0-indexe) = percussions GM
        forced = forced_map.get(track.index)

        if verbose:
            lo, hi = track.note_range
            guess = forced or ("percussion" if is_drum_track else gm_to_nbs(track.main_program))
            print(f"  Piste {track.index}: \"{track.name or '(sans nom)'}\" — "
                  f"{track.note_count} notes, canal {track.main_channel + 1}, "
                  f"programme GM {track.main_program} -> instrument devine: {guess}")

        # Allocation dynamique de "voies" (layers) pour eviter les collisions
        # quand plusieurs notes de la meme piste sonnent au meme tick (accords).
        lane_last_tick = []  # dernier tick NBS occupe par voie relative a cette piste
        track_layer_base = layer_cursor
        max_lane_used = 0

        for e in note_events:
            seconds = midi_tick_to_seconds(e.tick, tpq, tempo_changes)
            nbs_tick = int(round(seconds * tps))

            if is_drum_track and not forced:
                inst_name = DRUM_MAP.get(e.data1, "click")
                key = DRUM_KEY.get(inst_name, 45)
            else:
                inst_name = forced or gm_to_nbs(track.main_program)
                key = e.data1 - 21
                # transpose par octaves pour rester dans la plage NBS (0-87)
                while key < 0:
                    key += 12
                while key > 87:
                    key -= 12
                key = max(0, min(87, key))

            instrument = NAME_TO_ID.get(inst_name, 0)

            # trouve une voie libre a ce tick, sinon en cree une nouvelle
            lane = None
            for li, last in enumerate(lane_last_tick):
                if last != nbs_tick:
                    lane = li
                    break
            if lane is None:
                lane = len(lane_last_tick)
                lane_last_tick.append(nbs_tick)
            lane_last_tick[lane] = nbs_tick
            max_lane_used = max(max_lane_used, lane + 1)

            velocity = max(0, min(100, round(e.data2 / 127 * 100)))

            notes.append({
                "tick": nbs_tick,
                "layer": track_layer_base + lane,
                "instrument": instrument,
                "key": key,
                "velocity": velocity,
                "panning": 0,
                "pitch": 0,
            })

        layer_cursor += max(max_lane_used, 1)

    return notes, layer_cursor


def list_tracks(path_in):
    tracks, tpq, tempo_changes = parse_midi(path_in)
    print(f"{len(tracks)} piste(s), {tpq} ticks/noire")
    for track in tracks:
        if track.note_count == 0:
            continue
        lo, hi = track.note_range
        is_drum = track.main_channel == 9
        guess = "percussion (auto)" if is_drum else gm_to_nbs(track.main_program)
        print(f"  [{track.index}] \"{track.name or '(sans nom)'}\" — {track.note_count} notes, "
              f"canal {track.main_channel + 1}, programme GM {track.main_program}, "
              f"instrument devine: {guess}")


def main():
    parser = argparse.ArgumentParser(description="Convertit un fichier MIDI en fichier Note Block Studio (.nbs)")
    parser.add_argument("input", help="fichier .mid d'entree")
    parser.add_argument("output", nargs="?", help="fichier .nbs de sortie")
    parser.add_argument("--tps", type=float, default=20.0, help="ticks NBS par seconde (defaut 20)")
    parser.add_argument("--map", type=str, default="", help='ex: "0:harp,2:guitar,3:bass"')
    parser.add_argument("--list-tracks", action="store_true", help="liste les pistes et quitte")
    args = parser.parse_args()

    if args.list_tracks:
        list_tracks(args.input)
        return

    forced_map = {}
    if args.map:
        for part in args.map.split(","):
            idx, name = part.split(":")
            idx, name = int(idx.strip()), name.strip()
            if name not in NAME_TO_ID:
                sys.exit(f"Instrument inconnu: {name}. Choix possibles: {', '.join(NBS_INSTRUMENTS)}")
            forced_map[idx] = name

    output = args.output or (args.input.rsplit(".", 1)[0] + ".nbs")

    print(f"Lecture de {args.input} ...")
    notes, layer_count = convert(args.input, tps=args.tps, forced_map=forced_map)

    import os
    song_name = os.path.basename(args.input).rsplit(".", 1)[0]
    song_origin = os.path.basename(args.input)

    data = build_nbs(notes, layer_count, song_name, song_origin, args.tps)
    with open(output, "wb") as f:
        f.write(data)

    print(f"-> {output} ecrit : {len(notes)} notes, {layer_count} layer(s), {args.tps} ticks/s")


if __name__ == "__main__":
    main()
