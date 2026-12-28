"""Chat media types, decoded size limit, and signature checks."""

MEDIA_LIMIT_BYTES = 16 * 1024 * 1024
VIDEO_MIMES = frozenset(("video/mp4",))
AUDIO_FORMATS = {"wav": "audio/wav", "mp3": "audio/mpeg"}
AUDIO_MIMES = frozenset(AUDIO_FORMATS.values())


def matches_media_signature(data, mime):
    if mime == "video/mp4":
        return data[4:8] == b"ftyp"
    if mime == "audio/wav":
        return data.startswith(b"RIFF") and data[8:12] == b"WAVE"
    if mime == "audio/mpeg":
        return data.startswith(b"ID3") or (len(data) >= 4 and data[0] == 0xff and data[1] & 0xe0 == 0xe0)
    return False
