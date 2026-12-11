# Changelog

## 1.3.15 - 2026
- **New: the waveform on a new stick is shown in three bands (three colours).** CDJ Tool writes its player settings file (`PIONEER/DEVSETTING.DAT`) with waveform mode `4` instead of the template's value; a rekordbox 7.3.0 export writes `4` for three-band, a player left on blue writes `3`. The file's checksum (CRC16/CCITT over `0x68`–`0x87`, stored at `0x88`) is now computed, so the player accepts the changed file — checked against rekordbox's own file byte for byte. An existing `DEVSETTING.DAT` on the stick is not touched: the settings written by the player or by rekordbox stay.
- **The settings files are now documented.** `docs/FORMAT.md` and its Polish version describe `DEVSETTING.DAT`, `MYSETTING.DAT`, `MYSETTING2.DAT`, `DJMMYSETTING.DAT` and `CDJ/*.PDJ`: common layout, checksum position, and the waveform byte — compared against a rekordbox 7.3.0 export and a CDJ-3000.

## 1.3.14 - 2026
- **Fixed: playlist folders from Apple Music were flattened into the playlist name.** A playlist inside a folder appeared as one playlist called "Folder · Playlist", so the folder itself was missing on the stick. Folders are now real folders in the playlist tree, and the folder names are kept when only some tracks are selected. The XML source behaves the same way.

## 1.3.13 - 2026
- **Fixed: rekordbox 7 said "the device library is corrupted" (or crashed on opening the stick) while the CDJ read the same stick.** The database writer got five page-header details wrong, and rekordbox 7 checks them where the CDJ does not. (1) The table's index page listed every data page as a page with free slots, so rekordbox looked for free space in full pages and read a page that does not exist; the free list is now empty, as in rekordbox's own files. (2) The "first data page" field of the index page kept the value of an empty table (`0x03ffffff`); it now names the real first page. (3) A table's empty page candidate now lies past the end of the file, so rekordbox's scan stops instead of walking into page 0. (4) The dirty-row count and first row of each page (`0x20`/`0x22`) and the second row mask now follow rekordbox's rule, so its page manager no longer walks off the page. (5) No page holds more than 255 rows. Only rekordbox 7 was affected; the CDJ-2000 and the players read the old files without complaint.
- **New: choose what goes on the stick from Apple Music.** The Music library opens in the window (songs and playlists); pick some or all of them and only those are exported. The choice is stored with the export settings.

## 1.3.12 - 2026
- **Test version: the BeatThis network can now run on CoreML (Neural Engine / GPU) on Apple Silicon.** Opt-in only, via the `CDJ_BT_COREML` environment variable (`1` or `ane` = Neural Engine, `gpu` = GPU, `all` = CoreML decides); by default the network still runs on CPU, exactly as before. CoreML uses the `MLProgram` model format (required for this transformer) with CPU fallback for anything it does not take, and a failed CoreML session falls back to CPU with a line in the log — the export never fails because of CoreML. The journal now shows which providers the network actually used ("Sieć BeatThis: CoreML (MLProgram, …) + CPU" or "tylko CPU"). A measurement script is included (`tools/mesure_coreml.py`, run it on the Mac with onnxruntime 1.19.2). **No speed gain is promised: adopt CoreML only if measurements on the Mac show inference ≥ 30% faster, beat times agreeing to ~10 ms on ≥ 95% of beats, and no crash on 100 tracks; otherwise CPU stays.**

## 1.3.11 - 2026
- **Fixed: every release wiped the analysis cache, so the whole library was re-analysed.** The cache version was a hash of six whole engine files, so even a comment or a formatting constant invalidated all 1,567 tracks (three times in one day). The version is now a hash of the functions that actually compute the result (comments and docstrings ignored) plus the audio/analysis parameters — a comment change or a change to the beat-time ceiling no longer invalidates anything. **Migration: this release changes both the version computation and the cache key, so the analysis cache is NOT kept — every track is re-analysed once after the update; after that the cache survives releases that do not change the computation.**
- **Fixed: evicting a converted MP3 also lost its analysis.** The analysis cache key was computed on the converted MP3 (its mtime), so a re-converted MP3 meant a full re-analysis of the track. The key is now computed on the source file plus the conversion parameters (bitrate, converter version, ffmpeg id); an evicted MP3 is re-converted in seconds and the analysis is reused. The converted MP3 key is stored in the entry and checked on read.
- **The two caches now have separate limits** (`CDJ_CACHE_ANALIZY_MB`, default 512 MB, and `CDJ_CACHE_MP3_MB`, default 2048 MB) instead of one shared 2 GB limit, so one 10 MB MP3 no longer evicts ~300 analysis entries of 31 KB.
- **The cache purge never deletes files of the export in progress.** Files written after the export started are pinned; only files from earlier exports can be evicted mid-export.
- **Fixed: the memory gate underestimated RAM use ~18x, so the machine swapped.** Each analysis worker holds the 190 MB model plus ONNX arenas (~1 GB measured, ~62 MB estimated), so the gate now counts ~1 GB per worker and the number of worker processes is also capped by RAM. On a machine with plenty of RAM nothing changes.
- **Faster analysis: the mel spectrogram is computed once per track and network logits are cached per window.** Escalation (1, 2, 8 windows, whole track) used to recompute the spectrogram and re-run the network on windows it had already done (up to 19 window inferences for 8 needed). Results are identical — same computation, without the redundancy.

## 1.3.10 - 2026
- **Fixed: numpy warnings (divide by zero / overflow / invalid value) in the log from the colour preview and key detection.** The audio was not the cause: numpy 2.0 with Apple's maths library reports these warnings at every matrix multiplication on macOS, even when the data and the result are correct (checked: all values finite, colour matrix in −5…186 even on a clean file). The matrix computations (colour preview, key, beat detection) now run with the floating-point warnings off, so the log stays clean. A damaged file can still decode to audio with non-finite samples (inf/NaN): those are replaced with silence right after decoding, and the track is named in the log with the number of cleaned samples.
- **The log now shows where it lives and can be exported.** The Dziennik section shows the log file path (`~/Library/Application Support/CDJ-Tool/CDJ-Tool.log` on macOS), with an "Export log" button that downloads it and a "Reveal log file" button that shows it in the Finder (or Explorer on Windows). The backend serves the file at `/api/log` (404 when there is no log file yet).

## 1.3.9 - 2026
- **Fixed: a long analysis could stop with "disk disconnected" while the stick was still plugged in.** During a long analysis the stick does almost nothing, so macOS puts it to sleep and its volume disappears from `/Volumes` for a moment; one instant check was enough to abort the whole export. The check now retries for about 30 seconds before giving up, and the stick is gently touched (read-only, once a minute) during the analysis so it does not fall asleep. A track that fails to analyse still does not stop the export when the disks are present.

## 1.3.8 - 2026
- **Fixed: an editor correction on an MP3 moved to a WAV copy sat 20 ms late.** The reverse of the 1.3.7 case: a correction made on a stick MP3 lives in the CDJ axis (+20 ms for a file with a LAME header), while its WAV copy plays in the ffmpeg axis, so the grid came out 20 ms after the music. The shift now follows the source format: −20 ms for an MP3 with a LAME header, +6.7 ms for one without it, 0 for others.
- **Fixed: the beat grid of a set longer than about 71 minutes was cut off.** The time of a beat is a 32-bit field in milliseconds, and the safety limit was 4 294 967 (microseconds) instead of 4 294 967 295, so every beat after 71 min 35 s got the same time and the grid broke from there. The limit is now the field size.

## 1.3.7 - 2026
- **Fixed: an editor correction on a track converted to MP3 320 sat 20 ms before its own analysis grid.** The grid and cues you fixed in the editor for the original file keep their times, and the analysis of the converted MP3 gets the CDJ decoder shift (+20 ms), so the correction landed 20 ms early on the stick. It now gets the same shift as the analysis and as an imported rekordbox grid: one constant, `MP3_DEKODER_S`, drives all three. Files that stay AIFF or WAV are unchanged.

## 1.3.6 - 2026
- **Fixed: some tracks were skipped with "not a valid MP3: argument out of range".** A beat or a cue placed before the start of the track (negative time) was written into a 32-bit field, and the error dropped the whole track. Such times are clamped to 0 now, so the track is analysed and written. Measured on 12 tracks of the library: 2 errors before, 0 after.
- **The remaining time is realistic.** It was computed from the start of the job, so one first track finishing alone gave 2 000 minutes for 3 000 tracks. It now uses the completion times of the last finished tracks: about 20 minutes for that queue, which matches the measured 200 tracks per minute with 8 workers. Until four tracks have finished, the window says it is still estimating.

## 1.3.5 - 2026
- **Fixed: MP3 320 stayed off even with a full ffmpeg on the Mac.** The ffmpeg bundled in the app has no MP3 encoder, and the app only tested that one. It now looks for an ffmpeg with libmp3lame on the computer (Homebrew `/opt/homebrew/bin/ffmpeg` and `/usr/local/bin/ffmpeg`, then PATH) and uses it for the conversion; the log line says which binary it uses. `CDJ_FFMPEG` is no longer needed. Without any such ffmpeg, the conversion stays off with a clear message.
- **The MP3 320 messages are translated**: the reason of the warning stayed Polish in every language. It now follows the interface language.

## 1.3.4 - 2026
- **Fixed: a beat grid imported from rekordbox was 20 ms early on a stick with converted MP3s.** The tool moves its own grid 20 ms later for MP3, because a CDJ decodes MP3 about 20 ms later than an AIFF; a grid and cues taken from a rekordbox collection were kept at their file times, so they sat 20 ms before the analysis grid of the same track. Imported grids, hot cues and memory cues now get the same shift as the analysis. Files that stay AIFF or WAV keep their times unchanged.
- Measured on 6 tracks of the library: the MP3 320 conversion keeps BPM and grid identical (0.0 ms), and the converted MP3 has no extra delay from ffmpeg (the LAME header is read). The 20 ms on the stick is the CDJ decoder alone.

## 1.3.3 - 2026
- **Fixed: a converted track could overwrite a separate file with the same name.** The name-collision check skipped any file with the same stem and the target extension, so with `X.aiff` and `X.mp3` in one folder both went to the same `.mp3` path and the second replaced the first. Only the WAV working copy next to the original is ignored now, and the short suffix uses the original extension, so `X.aiff` and `X.mp3` always get two different paths.
- **Fixed: favourites no longer erase ratings you set.** When a track stopped being an Apple favourite, the pink row lost its stars too, including ratings set in rekordbox. The tool now records the rating it wrote (`oceny-nadane.json` in its cache folder) and removes the stars only if they are still the ones it wrote. The pink colour goes away, your own rating stays.
- **Fixed: an Apple Music 4-star rating is no longer raised to 5.** A favourite row gets the stars from Apple Music; only a heart without a rating gives 5 stars.
- **Fixed: FLAC in a folder source disappeared without a message when MP3 320 was on.** The folder source accepts FLAC whenever the conversion to MP3 320 is enabled, exactly like the library source: the `.flac` is converted and not skipped.
- **The MP3 cache limit now applies during the export.** The purge runs every 20 tracks instead of only at the end, so a 1 567-track export no longer writes about 15 GB into a 2 GB cache. Files written in the last two minutes are never purged.
- **System playlists are filtered by their Apple type** (`specialKind` from the Music app, `Master` in an XML export) and not by their name: a personal playlist called "Music" or "Library" is kept.
- **The bundled ffmpeg is rebuilt with the ALAC and 32-bit PCM decoders**, so the app can read ALAC files (analysis, and the tag/format check before a conversion) with its own ffmpeg. Encoding to MP3 still needs a separate ffmpeg with libmp3lame: the bundled one has no MP3 encoder, as before.

## 1.3.2 - 2026
- **Fixed: tracks overwriting each other when converting to MP3 320.** File names on the stick are cut to 44 characters, and the collision check looked at the file in the cache folder instead of the converted MP3 that actually goes on the stick, so two converted tracks with the same first 44 characters got one path and the second replaced the first. The check now uses the real target path (`.mp3` when converting), as the 1.1.1 fix does without conversion.
- **Fixed: ALAC files and FLAC with the FLAC option off never converted to MP3 320.** Reading the tags of a file for conversion ran the full CDJ format check first, which rejects ALAC, FLAC without the option, and 32-bit/float PCM. Tag reading for conversion now skips that check; the converted MP3 is still validated as before. The bundled ffmpeg recipe (`tools/build_ffmpeg.sh`) now also enables the `alac` and 32-bit/float PCM decoders, so a freshly built binary can decode them too.
- **Fixed: 4–5 star ratings are favourites now**, as the 1.2.0 changelog and the interface promise: a heart **or** 4–5 stars gives the pink colour, 5 stars and the Favourites playlist. A track that stops being a favourite loses the pink colour and the stars the tool gave it (ratings set in rekordbox are left alone).
- **Fixed: play counts, genre, rating and colour lost for converted tracks.** A track converted to MP3 320 is now matched with its earlier database row like a track re-encoded to WAV, so its id, play count, genre, rating and colour survive the next write. An editor correction made for the original file is also applied after conversion (the 20 ms shift of the converted MP3 is added to it since 1.3.7).
- **The Favourites playlist honours "no playlists"**, and the log no longer reports an empty Favourites playlist.
- **The MP3 cache is now capped.** Converted MP3s share the 2 GB cache limit with the analysis cache (least recently used first); without the cap the converted files grew without bound. The update manifest also drops tracks removed from the export, so it no longer grows forever.
- **The Music library (no export) works without a library package under `~/Music`.** When no package is found the app reads the active library straight from the Music app and says so in the library note; the most recently changed package is used when there are several, and a package chosen in the window is only a label — the content always comes from the Music app. The button is hidden on Windows, where there is no Music app, and the macOS Automation permission is mentioned in the note. A bad XML file now reports a readable error instead of a raw parser error.
- **Smaller fixes:** video `.m4a` files convert to MP3 with audio only (no cryptic ffmpeg error); converted MP3s keep only music tags (title, artist, album, key, artwork) instead of container junk; the cache is no longer trusted by size alone (a file must start with an MP3 header); the MP3 cache on Linux follows the XDG cache directory; UNC library paths (`file://server/share/...`) resolve correctly; the speed measurement no longer crashes on a file that disappears mid-read and no longer measures the app's working directory for an empty path; a fresh export with "no playlists" no longer crashes the database writer on empty playlist tables.

## 1.3.1 - 2026
- **Fixed: the speed measurement and the start with the Music library (no export).** The app only accepted an XML file as a library, so the new source failed the measurement (*measurement failed*) and the write could not start. Both checks now accept the library of the Music app as well.

## 1.3.0 - 2026
- **The Apple Music library without an export.** New button *Music library (no export)* reads the library straight from the Music app: tracks, file locations, playlists, hearts and ratings. There is nothing to export and the list is always current. macOS asks once for permission to control Music; the app does not need full disk access. The XML button stays for an exported copy or an older library. On a 1 570-track library the read takes about a second.

## 1.2.1 - 2026
- **The folder and file windows use the interface language.** The titles of the windows the app opens (music folders, USB stick, the Apple Music XML file, the copy folder) were always Polish. They now follow the language chosen in the window, in all six languages, in the app and in the browser.
- The note under the Apple Music library says where the XML file comes from: *Music → File → Library → Export Library…*

## 1.2.0 - 2026
- **Apple Music library as the source** (macOS): the music step takes the XML exported from Music (*File → Library → Export Library…*) instead of a folder. Files are found through their `Location` in the library, playlists from Apple Music become playlists on the stick, and tracks whose file is not on the computer (cloud only) are skipped and counted in the log. The library has no beat grid, cue points or key: the key is read from the tags or detected, the grid and cues come from the analysis, the editor, or the rekordbox/Traktor/Serato import.
- **Convert to MP3 320 kbit/s while writing** (option, off by default): AIFF, WAV, AAC, ALAC and FLAC become MP3 320 kbit/s on the stick, with the tags (including the key) and artwork of the original; the beat grid and cues are analysed on the converted file, so they match what the CDJ plays. Converted files stay in a cache on the computer. Needs an ffmpeg with `libmp3lame`; without it the option is turned off with a message and the export runs as before.
- **Favourites from Apple Music** (option, on by default with the library): tracks marked with a heart (`Loved`) or rated 4–5 stars get the pink colour (id 1), 5 stars and their own playlist on the stick. Other tracks keep their existing colour and rating. The colour and the stars are the rekordbox fields, so they show in rekordbox and on players that display colours.
- **The stick is updated, not rewritten:** the app now remembers (on the computer) the analysis files it wrote to each stick. Files that are still the same — same content, same size and date — are not read or written again. A new track, a changed cue or a file changed by the deck is written as before. This also restores a DAT file truncated by the deck, because its size and date differ.

## 1.1.1 - 2026
- **Fixed: tracks overwriting each other on the stick.** File names on the stick are cut to 44 characters. Two files in the same folder that start with the same 44 characters (for example `... (Remix)` and `... (Dub Remix)`) got one path, so the second copy replaced the first and the Pre-gig check only showed a size error. Such files now get a short checksum at the end of the name; other names are unchanged, so older sticks are not affected.
- **Characters forbidden on FAT/exFAT** (`\ / : * ? " < > |`) in file names are replaced with `_` on the stick, as was already done for folder names.
- **Artist and title from `Artist – Title` names:** an en dash or em dash with spaces is read like a normal hyphen, so such files no longer end up as "Unknown Artist".
- **Pre-gig check:** the detail texts no longer contain Polish words in other languages (size comparison, `._*` files and so on).
- **Smart playlist rows** with no name and no criteria are ignored; the playlist messages in the log are translated into all six languages.
- **Backup of the previous library** shows how many files are done (for example 120/340) while it runs.

## 1.1.0 - 2026
- **Fix titles in the library** (option *Fix titles in the library*, off by default): changes only the database on the stick, not the files. Removes web addresses and bracketed domains (e.g. `[EdmPacks.com]`), leading track numbers, takes the artist from a "Artist - Title" title when the artist is empty, and turns ALL-CAPS titles into normal capitals. Artist capitalisation is left alone (acronyms like VERO or ABBA are often intentional).
- **Pre-gig check** (*Tools*): reads the stick after writing and reports errors that can stop a track from loading (unreadable database or analysis files, a missing audio file, a size that differs from the database, a stick that does not return the file data) and notes (BPM outside 60–200, hot cue A after the first beat, very long paths, `._*` files). It changes nothing on the stick.
- **Smart playlists** (*Playlists and filter*): rules by BPM range, Camelot key (exact or neighbouring keys), genre, artist and comment. Each rule becomes a normal playlist on the stick, so the CDJ-2000 needs no change.
- **Similar tracks**: a playlist of tracks whose BPM is within a chosen percentage of a seed track and whose key is a Camelot neighbour. The seed is chosen by part of its file name.
- **Collection filter** before saving: genre, BPM range and date added. Empty filter = all tracks, as before.
- **Genre and comment from tags** are read. The comment is written to the stick; genre is used for filtering and rules in the app.
- **Playlists can be sorted** by BPM, or by key and then BPM (Camelot order: 1A, 1B, 2A, 2B ...). The CDJ plays tracks in the order of the playlist, so the order is written to the stick, including tracks that were already on it. Off by default; choose it next to *Subfolders as playlists*.
- **Warning for large collections:** above about 9,000 tracks the window says that the CDJ-2000 database may not fit. Measured limit with typical names: about 11,000 tracks.
- **Memory cues from phrases:** in the editor you can ask for suggested points (intro, drop, outro) from the same algorithm as the analysis, and add the ones you pick.
- **Corrected copy of a track:** saves the audio, analysis files and database to a folder you choose outside the stick. The original on the stick and the corrections on the computer stay unchanged.
- **Collection filter runs before analysis** for date and genre, so excluded tracks are not analysed. BPM is still checked after analysis.

## 1.0.12 - 2026
- **Damaged audio files are flagged.** A file with broken frames inside the track (the decoder reports errors) can stutter or hang on the CDJ even though the analysis looks fine. Such tracks now get a warning in the log and the summary says how many there are; the fix is *Re-encode to WAV* in the editor or a clean copy of the file. A broken frame in the last seconds of a file is ignored, because very many ordinary MP3s have one and it cannot be heard.
- **The player preset and options are remembered again.** Several settings saved at the same moment could corrupt the settings file, and the app then started with the defaults (stock CDJ-2000, default language). Saving is now serialized, and the preset saved earlier is no longer overwritten at startup.
- Loading a large Traktor collection shows the elapsed time instead of a static "Loading…".

## 1.0.10 - 2026
- **Import of beat grids and cues** from other DJ software, used instead of the app's own analysis every time the stick is written (*Tools → Import beat grids and cues*): **rekordbox** (collection exported to XML: tempo changes, hot cues, memory cues), **Traktor** (`collection.nml`, found automatically or loaded as a file: grid markers, hot cues) and **Serato** (data stored in MP3, WAV and AIFF files, optional). Imported hot cues take their slots and the remaining slots keep the automatic cues, so the RaftTone mod still gets a full A–F bank. A correction made in the editor takes priority. Traktor and Serato import is a test version (their MP3 time base can differ by a frame from the CDJ's).
- **Re-encode to WAV** button in the editor for tracks that stutter or hang on the CDJ: a WAV copy (16 bit, stereo) is made on the stick and takes the track's place in the library, with the same playlists and artwork; the original file stays on the stick. The track is remembered and goes as WAV on later writes from the music folder too. The list can be cleared in the editor card.
- **Tracks whose tempo changes** (for example transition edits going from 104 to 128 BPM) get a dynamic beat grid: even sections have a straight grid, the transition follows the beats found by the network. Checked only when the network disagrees with a constant grid, so ordinary tracks are analysed exactly as before.
- **Windows:** a folder path can be pasted into the music step (the browser cannot pass the path of a dragged folder; Explorer: Shift + right-click → Copy as path).
- A file dropped onto the window can no longer replace the app's page; a dropped rekordbox or Traktor collection file is imported.

## 1.0.9 - 2026
- **Beat grid and cue editor** for tracks already on the stick: coloured waveform with grid lines, hot cues A–F and memory cues; playback with an optional metronome; shift the grid by 1 or 10 ms, put the nearest beat on the cursor, set the bar's "1", change BPM (±0.01, ×2, ÷2); set, move or delete hot cues and memory cues (optionally snapped to beats). Saving rewrites the analysis files and the tempo in the database on the stick, and the correction is kept on the computer, so the next time the stick is written the track gets your grid and cues instead of the automatic ones.
- **Hip-hop and other slow tracks** (about 65–90 BPM) are no longer analysed at double tempo: when the beat-tracking network clearly hears every other beat, BPM and grid are halved and the grid sits on the kicks instead of between them.
- Editor: ÷2 and ×2 keep the existing beat lines and the bar's "1" in place instead of rebuilding the grid from the beat nearest the cursor.
- **Messages in your language:** the log, progress steps, warnings and error messages are now translated when the app language is not Polish (also lines already in the log when you switch the language).
- The app version is shown at the bottom of the window.
- The summary tiles at the end also appear when several folders are written in one go: totals for all folders (tracks, skipped files, artwork, cache, time) and the number of folders.
- **Clear message when the USB stick fails or disconnects while writing** (I/O errors such as Errno 5 and 14) instead of "Unexpected error"; the same for the music disk and a full stick. After an error the progress header says so instead of the last step.
- The progress bar and remaining time now move while the background copy is being finished.
- Formatting is locked while writing; after formatting, the panel no longer shows the old drive name.
- The app remembers the language and options between launches (they are now kept in a settings file, not in the window's storage, which was lost on every start).
- "Prepare formatting" shows right away that the disk is being checked.
- No autocorrect in text fields (macOS changed e.g. "Doja" to "Doją" in the editor search).
- File names starting with a key or tempo from DJ software ("12A - Artist - Title", "1A - 128 - …") no longer put the key into the artist field.
- Speed test: when the files are still in the system's memory (read shortly before), the result is marked as such and the previous real measurement of the disk is used.
- Finishing the write no longer waits forever when another disk (e.g. a faulty USB stick) hangs the system.
- **Drag and drop (Mac):** drop a music folder onto the window to add it; dropping the USB stick itself selects it as the target.

## 1.0.8 - 2026
- **Simpler window.** Three steps instead of four (Music, USB stick, Options), short option names in two columns with the full explanation behind an *i* button, a player switch (*CDJ-2000* / *CDJ-2000 with RaftTone mod* / *Custom*) that sets the mod-specific options in one click, rarely changed options under *Advanced*, formatting and the speed measurement under *Tools*. The Start button stays visible with one sentence saying what will happen, and the settings fold away while the app works.
- **Summary at the end**: tracks written, files skipped, artwork (and how many from the internet), tags filled from names, results taken from the cache, total time and time per track, disk write speed and format. Skipped files are now listed by name (before: "unknown").
- **Short disk test before the run** (write, read back and verify, read source files, file system): a failing or read-only stick stops the run in seconds instead of after the analysis, and a format the CDJ-2000 cannot read (e.g. exFAT) is flagged.
- **Faster analysis of large libraries.** New option *Full power* (on by default): analysis runs on all CPU cores but two (before: half of them, at most 6), with a larger share of free memory, and numeric libraries in the worker processes use one thread each. The heuristic bar-phase step now runs only when the neural network has not decided it (same results, about 10% less work per track).
- Analysis worker processes give freed memory back to the system after every track. Before, each kept up to 1 GB, and on a 16 GB Mac seven of them pushed the system into swap.
- Artwork (from tags and, with the option on, from the internet) is now looked up in the background while tracks are being analysed, instead of after the whole analysis.
- **The log (Dziennik) shows each track**: BPM, key and its source, tags filled from the file name, results taken from the cache, and whether artwork was found in the file, on the internet or not at all. It scrolls and keeps the last 200 lines.
- **Backup no longer stops a long run because of one unreadable file.** Before replacing the stick contents, unreadable analysis files are skipped (and listed in the log); the run stops only if the database itself cannot be copied, and the message now names the file and the reason and warns that formatting would also erase music kept on the same drive.
- Saved analysis results survive app updates that do not touch the analysis itself (log, artwork, writing to the stick), so re-writing a large library after an update takes minutes instead of a full re-analysis.
- **A drive that disconnects during the run stops it with a clear message** (which drive, how many tracks were done, what to check) instead of marking every remaining track as a broken MP3. Tracks already analysed come from the cache on the next run.
- The log now shows how long the analysis took per track and how long the app waited for copying to the stick, so a slow stick is easy to spot.

## 1.0.7 - 2026
- **Album artwork on the CDJ.** The cover embedded in the file tags (MP3/WAV/AIFF ID3, M4A, FLAC) is written as rekordbox does: 80x80 and 240x240 JPEG in `PIONEER/Artwork/00001` plus the artwork table in `export.pdb`. One file per distinct image, same id on re-export. On by default, can be switched off.
- **Optional: missing artwork from the internet** (off by default). Tracks without a cover in their tags are looked up by artist and title (or the file name "Artist - Title") on Deezer, then Apple iTunes; only those strings are sent. Results, including "not found", are cached on the computer, and the lookup stops after a few failures when there is no network.
- **Missing tags filled from names.** A file without artist/title tags gets them from its name ("Artist - Title.mp3", "_" read as a comma), and the album and year from the folder ("Artist - Album 2011") when the artist matches. Existing tags are never changed.
- **Long tracks and DJ sets up to 3 hours** (option, on by default; before: tracks over 45 min were skipped). Recordings over 20 min are analysed in 3-minute sections, so memory use no longer grows 15x with length (37 min set: about 1.2 GB). Sections with the same tempo and phase are joined, and the exact point where the next track starts is found from the Beat This! beats of the whole recording, giving a dynamic beat grid as rekordbox writes it (tempo of each beat in PQTZ/PQT2). Key detection is skipped for sets (the key from the tag is still used). Normal tracks are analysed exactly as before.

## 1.0.6 - 2026
- **Fixed for real: CDJ Tool no longer shows "nie uruchomił składnika analizy" after the Mac sleeps.** The fix from 1.0.4 never reached the Apple Silicon installers: the build copied the launcher from an old app bundle instead of compiling it from the source. `build_installer.sh` now always compiles the launcher from `CDJToolApp.swift`.
- In the Mac/Windows app the analysis component no longer stops itself when the window has been quiet for a minute (after sleep, WebKit pauses the page and that looked like a closed window). It now stops only together with the app. If it still ends unexpectedly, the app starts it again (up to 5 tries in a row) instead of showing an error.
- The *Eject* button falls back to the selected stick when the job did not report one, and the error message shows the path it received.
- **Key (test version):** CDJ Tool writes the musical key of each track to the stick (classic notation such as Am, or Camelot such as 8A); a CDJ-2000 with firmware 4.33 shows KEY when browsing. When a file already has a key in its tags (TKEY/initialkey, e.g. from the store), that key is used, so the stick matches the store and rekordbox; files without one are analysed (pitch-class profiles, which like other detectors sometimes confuse relative keys or keys a fifth apart). Keys already in the library are kept when tracks are added. On 15 test tracks the keys matched a rekordbox export 15/15.
- **Playlists that mirror your folders:** subfolders become playlist folders, so the Playlist view on the CDJ shows your folder structure with BPM, key and waveform right away. (The Folder view of a CDJ-2000 measures BPM itself and ignores both the database and BPM tags in the file; tested on the deck.) Option *Subfolders as playlist folders*, on by default.
- Fixed: tags containing `#`, `=`, `;` or `\` were read with an extra backslash (e.g. a title "Track #1" appeared as "Track \#1").
- **Beat grid lines up with the music much better.** Checked against a rekordbox export of 15 tracks: the median grid error dropped from 83 ms to 9 ms. Two causes were fixed: (1) the grid phase now comes from the Beat This! network (the strongest cluster of its beats, so it ignores beats it also marks between the real ones), placing the line on the kick's attack instead of the peak of its bass; the previous energy heuristic stays as a fallback; (2) MP3 files without gapless (LAME) information are played by the CDJ about 47 ms earlier than ffmpeg decodes them, so for those files the grid, waveforms and cues are now moved together by that amount. Tracks where rekordbox made a dynamic (wandering) grid still differ by up to ~80 ms, because CDJ Tool writes a constant tempo.
- **For the RaftTone mod v1.1:** every track now gets a full set of 6 hot cues (A–F). The first ones follow the music in time order: start, groove, first drop, first break, then outro, last drop and last break; when a track has fewer such points, the rest are taken from its memory cues and phrase starts (every 16 bars), as far from the others as possible. Hot cues A–C are the same as before. On the deck the mod froze while trying to save an empty D–F slot, so the bank is never left empty. The DAT file keeps A–C (all the CDJ-2000 firmware knows) and the EXT file holds all six; the mod shows D–F from it (checked on a deck). Option *Hot Cue Auto Load* marks tracks "ON" like rekordbox (used when the player's UTILITY is set to rekordbox SETTING; off by default).
- **Faster analysis:** the first tempo search runs on the 2 minutes with the strongest bass instead of the whole track (the final 0.001 BPM pass still uses the whole track; same BPM on all 15 test tracks), and tracks where the network marks beats in between the real ones now use 8 fragments before falling back to the whole track. Analysis time on the 15 test tracks dropped by about 40%.
- **3-band waveform (test version):** option *3-band waveform* also writes `ANLZ0000.2EX`, the third analysis file rekordbox exports (PWV7 detail and PWV6 preview with low, mid and high bands, plus PWVC and PVDI). Tag layout matches a rekordbox export; band scales were fitted to rekordbox on 15 tracks. For the RaftTone mod's 3BAND mode and CDJ-3000 players over LINK; a stock CDJ-2000 ignores the file. Off by default (about 190 KB more per track).
- **Edits made on the deck are kept:** the RaftTone mod v1.1 saves beat grid edits and its D–F hot cue bank in its own files (`PIONEER/MODGRID.BIN`, `PIONEER/MODHCUE.BIN`), keyed by each track's analysis folder, which depends only on the track's path on the stick. CDJ Tool never changes these files, and keeps them even when it replaces the stick contents, so the edits survive writing the stick again.
- Checked on an Intel Mac and on Windows as well as on Apple Silicon. README and install notes now list all three downloads; new screenshots.
- Build: the DMG step retries when macOS reports the disk image as busy.

## 1.0.5 - 2026
- **Background copy:** each track is copied to the stick as soon as its analysis finishes, while the next tracks are still being analysed. The write step at the end only copies what is left. Files are written under a temporary name and renamed when complete, and the database is still written last, so stopping a run never leaves a cut-off file under a name the previous library uses. Used only when the stick has room for all files; option *Copy each track in the background* (on by default).
- **Keep awake:** the computer does not go to sleep while CDJ Tool analyses and writes (macOS: `caffeinate`, Windows: `SetThreadExecutionState`). The block ends with the job, also when it is cancelled. Option *Keep the computer awake* (on by default). Closing a laptop lid still puts it to sleep.
- The free-space check no longer counts audio files that are already on the stick with the same size (they are not copied again).
- Tests for the background copy (same files on the stick with and without it, no temporary files left).

## 1.0.4 - 2026
- Fixed CDJ Tool showing "nie uruchomił składnika analizy" after the Mac sleeps. The analysis component is now restarted automatically after a clean exit, and the idle watchdog waits for several checks before it quits, so a wake-up no longer closes it.
- When writing several folders at once, a folder with no supported audio files (for example one holding only samples in another format) is now skipped and listed on the final screen, instead of stopping the whole queue. The message also names the folder and no longer says "MP3" only; if the folder holds FLAC files while the FLAC option is off, it says so. Added a test.
- New look: colours taken from the app icon, larger Start button and waveform previews.

## 1.0.3 - 2026
- Fixed a bug where analysing fewer than 4 files at once could skip a track with "The weights and list don't have the same length" (or, rarely, use the wrong beat grid offset). The per-track caches added in 1.0.2 are now local to each analysis thread. Added a regression test. Libraries of 4 or more files were not affected.
- Documented the hardware test of optional FLAC on a CDJ-2000 with the RaftTone mod: tracks load and play, but hot cues load slowly and the player does not use the exported BPM/beat grid, so FLAC performs worse than MP3. It stays optional and experimental.

## 1.0.2 - 2026
- **Optional FLAC** (experimental) for a CDJ-2000 running the RaftTone mod, which plays FLAC (stereo, 16 or 24 bit, 44.1 or 48 kHz). Off by default, because a stock CDJ-2000 cannot play FLAC. Rebuild the bundled ffmpeg with `tools/build_ffmpeg.sh` to decode FLAC.
- Analysis is about 12 % faster per track with byte-identical results (the same filters and histograms are no longer computed twice; verified by tests), and ffmpeg decodes with one thread so parallel tracks do not fight over the CPU.
- Analysis runs in separate processes but uses at most half of the CPU cores, so the Mac stays cooler and responsive.
- Fixed the **Cancel** button (a proper confirmation dialog instead of the system one that the app window blocked).
- Waveform previews load in one batch request and are smaller.
- Formatting the stick: when it fails, the app now explains what to try (reconnect, format in Disk Utility, the stick may be faulty). After a successful format the old results list is cleared.
- Fixed language switching: the track info line and the format result are now translated when you change the language.
- Docs: screenshots (English and Polish) added to both READMEs.
- Docs: compatibility table (which players work, OneLibrary-only players are not supported), RaftTone mod section, licenses in plain words. License texts of ONNX Runtime and Beat This! are now shipped with the app. Added `SECURITY.md`, `CODE_OF_CONDUCT.md`, tests for FLAC and for the speed-ups.

## 1.0.1 - 2026
- Analysis cache: tracks analysed before (same file, size and date) are not analysed again, so re-exports and adding a few tracks to a large library take seconds. Cache is capped at 2 GB.
- Analysis runs at lower priority, so the Mac stays responsive during long runs.
- The main CUE and hot cue A sit at the start of the sound (like the CDJ Auto Cue), and Hot Cue Auto Load is off, so hot cues are only marked until you call them.
- Beat grid and the red line: the bar phase (which beat is beat 1) is now voted from the Beat This! neural network (CPJKU, ISMIR 2024, MIT; runs offline through ONNX Runtime), falling back to the old heuristic when the model is unavailable. Checked against Rekordbox on 15 tracks.
- HOT CUE and Memory Cue are generated automatically (start of the groove, drop, break, outro on 8-bar phrase boundaries) and written as PCOB (DAT and EXT) and PCO2 (EXT).
- Colour waveform: `PWV5` (detail) and `PWV4` (preview) are now written to `ANLZ0000.EXT` (low/mid/high bands as R/G/B, fitted to a Rekordbox export of 15 tracks), so the small overview waveform is no longer blue only.
- Faster analysis: the neural network now listens to the strongest ~30 s bass section of a track instead of the whole file (widening to 2, 4 sections or the whole track when the vote is unclear) (same bar phase on all 15 test tracks, falling back to the full track when the vote is unclear), about 4x faster overall. Added a "Mix in" memory cue 16 bars before the first drop.
- Several source folders: add as many folders as you like; they are written one after another, each as its own playlist (named after the folder) into the same library.
- BPM shows on the CDJ-2000 immediately (no own analysis by the player): the `PQT2` tag is now written to `ANLZ0000.EXT`, byte-identical to a Rekordbox export (verified on 15 tracks).
- Beat grid: the red line (beat 1 of the bar) is placed where the main beat starts after an intro or breakdown (kick-start detection with a novelty-vote fallback). Verified on a CDJ-2000.
- Beat times written to the millisecond like Rekordbox; empty `s4` string in track rows like Rekordbox.
- Note: the CDJ-2000 Folder view does not use the analysis data; use All Tracks or Playlist.

## 1.0.0 - 2026

First public release.

- Analysis of MP3, AAC (.m4a), WAV and AIFF: BPM, beat grid, overview and detailed waveforms.
- Writes `export.pdb`, `ANLZ0000.DAT` and `ANLZ0000.EXT` loadable by a CDJ-2000.
- Adds new tracks to the library already on the stick (default) or replaces it with a backup.
- Fixed `E-8709` caused by unaligned long strings in track rows of the database.
- Speed measurement, parallel analysis limited to 80 % of throughput, RAM limit, time estimate.
- Optional FAT32 (MBR) formatting, reliable eject.
- Interface in Polish, English, German, French, Spanish and Italian.
- Offline macOS app (Apple Silicon, macOS 14+), ad-hoc signed.
