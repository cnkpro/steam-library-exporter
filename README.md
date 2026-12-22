# steam-library-exporter

Offline Python 3 script that exports one local Steam account's game library and cached inventory to CSV.

- **Offline:** reads only local Steam files (`libraryfolders.vdf`, app manifests, `appinfo.vdf`, `localconfig.vdf`, inventory cache). No network calls, no API key.
- **No dependencies:** Python 3 standard library only.
- **Cross-platform:** macOS, Windows and Linux (auto-detects the Steam install).

## Usage

```bash
python3 steam_library.py
```

Writes next to the script:

- `steam_library.csv` — games: appid, name, installed, hours played, last played
- `steam_inventory.csv` — items from the local inventory cache: names, quantities, tradable/marketable flags, acquired dates

### Options

| Flag | Description |
|---|---|
| `--account ID` | userdata account id to export (a SteamID64 is converted); default: most recently used account |
| `--hide-playtime` | omit playtime hours from the CSV and don't sort rows by hours |
| `--hide-personal` | omit last-played dates and the account id from the output |

Run `python3 steam_library.py --help` for details. Steam must have been run on the machine at least once so its local files exist.

## License

MIT
