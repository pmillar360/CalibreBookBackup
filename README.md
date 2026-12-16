# Book Backup

Back up one ebook file per book to a folder on your computer. Choose a local iCloud Drive, OneDrive or Dropbox folder to let its desktop client upload those copies. The plugin cannot confirm upload status. It does not back up Calibre’s database, custom columns or separate covers.

## Install on Calibre 9.20 or newer

1. Open **Preferences → Plugins → Load plugin from file** and choose **dist/BookBackup.zip** without extracting it.
2. Add **Book Backup** to the main toolbar when prompted and restart Calibre. If needed, use **Preferences → Toolbars & menus → The main toolbar**.
3. Switch to the library you want to back up. Open **Book Backup → Settings**, check the displayed library path and enable backups. Browse to an existing, dedicated folder outside any Calibre library. For a first test, use an empty folder.
4. Save, run **Preview Backup**, then **Back Up Now**. Both use the entire current library, regardless of search or selection. Review **Last Backup Report** for skips, conflicts and errors.
5. For a different library, configure a different destination or leave backups disabled. Each library starts disabled. Switching libraries cancels pending work. A moved library requires setup again.

## Choose formats

Enter formats in priority order, separated by commas. With **EPUB, MOBI**, a book with both formats gets one EPUB. A MOBI-only book gets a MOBI. Add **AZW3** to include it as a third choice. Preview and backup reports list all available formats for skipped books, for example **Skipped — no preferred format (available: AZW3, PDF)**. Records without files show **Skipped — no files attached**.

Optional conversion requires EPUB first. If EPUB is missing, the plugin runs Calibre’s ebook-convert on a temporary copy of the first available listed fallback. Only the resulting EPUB goes into the backup. A failed conversion is reported and leaves any previous backup in place. Preview reports pending conversions without performing them. Conversion quality depends on the source.

## Background jobs

Open Calibre’s **Jobs** list to track progress, see details or cancel a run. Manual and automatic backups finish with a brief status message. Open **Book Backup → Last Backup Report** for details. Preview opens its results when ready.

**Automatically back up newly added books** is off by default. It groups new records added within three seconds into one background job. Only those books are processed. Adding a format to an older book does not trigger a backup. Books added during a run wait for the next job.

Automatic jobs check the expected file and matching entries in the backup manifest without walking the destination folder. Run **Back Up Now** once when connecting an existing collection so matching files in other locations can be recognized. Use it again for earlier books, later edits, delayed formats or missed events.

## Using an existing backup

Enabling backups creates a backup marker file in the destination folder. Keep it with the folder. It records library ownership, file paths and checksums. A folder already bound to another library is rejected. For a folder with no marker, check its contents yourself before assigning it. Use one writer at a time and allow the cloud client to finish syncing between machines.

- The plugin uses Calibre’s first author and title to create **Author/Title - Author.epub**. Manual backups and previews look for byte-identical files of the same format anywhere under the destination, including files with different names. Reading cloud-only files can trigger downloads.
- Existing files remain in place. If the same name contains different bytes, a stable suffix keeps the copies separate. Metadata edits or earlier conversions can produce different bytes even for the same edition. The plugin never cleans up pre-existing duplicates.
- The plugin updates its own verified copies when the source changes. It may retire the previous managed file after a successful rename or format change. Changes made outside Calibre are reported as conflicts. Books removed from Calibre stay in the backup.
- Missing folders or markers stop backup. Reconnect the drive or restore the marker. Registering a folder again without its marker treats all existing files as external.
- The standalone organizer remains independent. Avoid running it against the destination while a backup is active.

## Build and test in PowerShell

Run from the project directory in a separate PowerShell session with Calibre on PATH. The test configuration stays separate from your regular Calibre preferences. Close this shell afterwards.

```powershell
$env:CALIBRE_CONFIG_DIRECTORY = "$PWD\.test-config-local"
New-Item -ItemType Directory -Force -Path $env:CALIBRE_CONFIG_DIRECTORY | Out-Null
$env:QT_QPA_PLATFORM = "offscreen"
calibre-debug -e build.py
calibre-customize -a dist\BookBackup.zip
calibre-debug -e test_plugin.py
```

The tests use disposable Calibre libraries, an offscreen Qt window and a real TXT-to-EPUB conversion.
