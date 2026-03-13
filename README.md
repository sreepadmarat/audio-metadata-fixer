# 🎵 Audio Metadata Fixer

A Python script that automatically fixes filenames and metadata tags for large music libraries using the iTunes Search API.

## Features

- ✅ Fetches correct metadata from iTunes Search API (no API key required)
- ✅ Fixes all tags: title, artist, album, year, track number, genre
- ✅ Renames files to clean `Song Title.ext` format
- ✅ Supports FLAC, MP3, M4A/AAC, WAV, OGG
- ✅ Smart filename parsing — strips leading track numbers (`004.`, `01 -`, `1_`) and trailing artist names
- ✅ Dry run mode — preview all changes before applying
- ✅ Skips non-audio files (JPG, .nomedia, etc.) safely
- ✅ Rate limit protection — won't get banned by iTunes API
- ✅ Full log saved to `fix_audio.log`

## Requirements

```bash
pip install mutagen requests
```

## Usage

**Always dry run first:**
```bash
python fix_audio_metadata.py /path/to/music --dry-run
```

**Run for real:**
```bash
python fix_audio_metadata.py /path/to/music
```

**Verbose output:**
```bash
python fix_audio_metadata.py /path/to/music --verbose
```

## Example Output

```
INFO  Found 587 audio files under '/home/user/Music'
INFO  Skipping: (no extension): 2, .jpg: 312
INFO  [1/587] 004. Anti-Hero.flac
INFO    ✓ Match: 'Anti-Hero' by 'Taylor Swift'  [Midnights (3am Edition)]  (2022)
INFO    Tags written → title='Anti-Hero' | artist='Taylor Swift' | album='Midnights (3am Edition)' | year='2022' | genre='Pop'
INFO    Renamed: '004. Anti-Hero.flac'  →  'Anti-Hero.flac'
INFO  [2/587] 01 - Tum Hi Ho.flac
INFO    ✓ Match: 'Tum Hi Ho' by 'Mithoon & Arijit Singh'  [Aashiqui 2]  (2013)
INFO    Tags written → title='Tum Hi Ho' | artist='Mithoon & Arijit Singh' | album='Aashiqui 2' | year='2013' | genre='Bollywood'
INFO    Renamed: '01 - Tum Hi Ho.flac'  →  'Tum Hi Ho.flac'
```

## Supported Formats

| Format | Read Tags | Write Tags |
|--------|-----------|------------|
| FLAC   | ✅        | ✅         |
| MP3    | ✅        | ✅         |
| M4A/AAC| ✅        | ✅         |
| WAV    | ✅        | ✅         |
| OGG    | ✅        | ✅         |

## How It Works

1. Scans the directory recursively for audio files
2. Reads existing tags from each file as search hints
3. Cleans up the filename (strips track numbers, artist suffixes) as a fallback hint
4. Queries iTunes Search API with progressive fallback queries
5. Writes corrected tags back to the file
6. Renames the file to `Song Title.ext`
7. Files with no confident match are left untouched

## Notes

- The script uses `country=IN` in iTunes API queries for better Bollywood/Indian music coverage
- Files that can't be matched are skipped safely — nothing is lost
- If you get 403 errors, you may be temporarily rate limited — wait a few hours or switch networks
- A full log is always written to `fix_audio.log` in the directory where you run the script

## License

MIT
