# bookorbit-kindle-fix

Keeps every EPUB in your [BookOrbit](https://github.com/bookorbit/bookorbit) library ready for
Amazon's Send to Kindle, so books emailed from BookOrbit to a Kindle are not rejected or garbled.

It runs next to BookOrbit, asks BookOrbit's API for the EPUBs in each library every few minutes,
and repairs the ones Amazon chokes on. New books get fixed shortly after BookOrbit imports them.

The fixes are a Python port of [innocenat/kindle-epub-fix](https://github.com/innocenat/kindle-epub-fix):

- **Language.** A missing or invalid `dc:language` (such as `English`) becomes a proper code (`en`).
  Amazon refuses books without one.
- **Encoding.** XHTML files without an XML declaration get one, so accented letters don't turn into mojibake.
- **Body links.** Links to an id on `<body>`, common in tables of contents, dead-end on Kindle.
  They now point at the top of the file instead.
- **Missing images.** `<img>` tags pointing at files that aren't in the book are removed,
  because they stop the Kindle rendering the whole chapter.

Books that only come as MOBI or AZW3 get an EPUB made next to them by
[kindle-sender](https://github.com/mottipython/kindle-sender)'s built-in converter (no calibre),
already fixed. The original file stays, and BookOrbit adds the EPUB to the same book when it next
scans the folder.

Files are fixed in place and only replaced once the repaired copy checks out. BookOrbit keeps the
same book and file records. Standard library Python, no dependencies.

## Setup

1. In BookOrbit, open **Settings, API Keys** and create a key.
2. Add the service to the compose file that runs BookOrbit. Mount your library at the **same
   path** BookOrbit uses (`/books` in BookOrbit's own compose file):

   ```yaml
   kindle-fix:
     image: ghcr.io/mottipython/bookorbit-kindle-fix:latest
     restart: unless-stopped
     environment:
       BOOKORBIT_URL: http://app:3000      # BookOrbit's service name and internal port
       BOOKORBIT_API_KEY: bok_your_key_here
       DRY_RUN: "true"                     # change to "false" once you've read the log
     volumes:
       - /path/to/your/library:/books
       - kindle-fix-state:/state
     read_only: true
     cap_drop: [ALL]
     security_opt: [no-new-privileges:true]

   volumes:
     kindle-fix-state:
   ```

3. `docker compose up -d kindle-fix`, then `docker compose logs -f kindle-fix`.
   The first sweep lists every book it **would** fix and changes nothing.
4. When you're happy, set `DRY_RUN: "false"` and run `docker compose up -d kindle-fix` again.
   It fixes those books, then keeps watching for new ones.

The container runs as user 1000:1000. If your library belongs to another user, add
`user: "UID:GID"` with that owner's ids. Or start it as root with `user: "0:0"` and set `PUID` and
`PGID`: it takes ownership of `/state`, then drops to those ids before touching any book. The
Unraid template does this, with 99:100.

## Settings

| Variable | Default | |
|---|---|---|
| `BOOKORBIT_URL` | `http://app:3000` | Where the container reaches BookOrbit. |
| `BOOKORBIT_API_KEY` | | The API key. |
| `BOOKORBIT_KEY_FILE` | `/config/apikey` | Read instead when `BOOKORBIT_API_KEY` is unset, for keeping the key out of the compose file. |
| `DRY_RUN` | `true` | Only report what would change. |
| `INTERVAL` | `300` | Seconds between sweeps. |
| `DEFAULT_LANGUAGE` | `en` | Code used when a book's language can't be worked out. |
| `BOOKS_DIR` | `/books` | Only files under this folder are ever touched. |
| `CONVERT_FORMATS` | `mobi,azw3,azw` | Formats turned into EPUB when a book has no EPUB. Empty to turn conversion off. |
| `PUID`, `PGID` | `1000` | Ids to run as when the container is started as root. |

## Limits

- It relies on BookOrbit's HTTP API, which BookOrbit doesn't promise is stable.
- A fixed file has a new checksum. A copy already downloaded to a KOReader device may lose its
  synced reading position once. Download the book again to pick it back up.
- If BookOrbit writes metadata back into a file and puts back an invalid language, the next sweep
  fixes it again.
- Read-only libraries are skipped.
- DRM-protected MOBI/AZW3 files can't be converted. The failure is logged once and the file is
  tried again only if it changes.

## Development

```sh
python -I -m unittest discover -s tests -v
```

The tests run against a fake BookOrbit API and include a fuzz test that feeds damaged EPUBs to the fixer.
