# Licensing

An engineering inventory, not legal advice.

## This repository

Our code and documents are [MIT](../LICENSE), with one exception, below. A permissive licence is needed: the firmware links with
a proprietary library, which a copyleft licence would not allow in a distributed binary.

One directory is **not** MIT: `fw/third_party/xiaomi-lywsd02-waveforms/`. It holds the e-ink waveform
tables of panel types WF, LN, W2 and W3, copied from the stock firmware because these displays can't be
driven without them. Nobody gave
permission for that. Its `LICENSE` says so, `WHENCE` records the source, and a rights holder can have
it removed by opening an issue. Without the directory the build extracts the same tables from your
own stock image (`STOCK_IMG`).

Some other files state facts about the stock firmware. They are written by us, hold none of its code and are
under MIT:

- the segment maps of the display types (`fw/drivers/eink/eink_font.c`,
  [`eink-segment-map.md`](eink-segment-map.md)): which line of the display drives which segment;
- the symbol table of the emulator (`tools/emu/stock_symbols.tsv`): entry points, with names of ours,
  for the comparison with your own copy of the stock image;
- the model of the bootloader (`tools/emu/bootloader_model.py`), and the same rules in `tools/ble` and in the
  boot guard: how it picks and checks a bank.

## Not here, and why

| Component | Terms | What to do |
|---|---|---|
| Dialog SDK 6 (sources, configuration templates, ROM symbol table) | proprietary, no redistribution | download it from Renesas; `tools/setup_sdk.sh` unpacks it |
| BLE stack (`da14585_586.lib` and the mask ROM) | proprietary | comes with the SDK and the chip |
| built images (`.img`) | contain parts of that library | not in the releases; build your own |
| stock firmware image, and dumps of a clock | Xiaomi's and Dialog's copyright, and a dump holds the owner's keys | use your own copy, never commit it |
| Renesas manuals, other people's teardown photos | their authors' copyright | links in the documents |

`sdk/`, `stock/` and `dumps/` are git-ignored for this reason. `fw/tools/check_publishable.sh` checks
every tracked file for vendor text, stock-derived data, binaries and personal data, and the commits that
are not in `origin/main` for e-mail addresses other than GitHub's `noreply` ones. CI does not check the
addresses, and neither does a clone without `origin/main`; so run it before you push.

## How the firmware uses the SDK

- `fw/config/*.h` have the file names and macro names the SDK expects; the files are ours.
- Fixes to SDK sources are `fw/sdk-edits/*.edit`: line numbers, the hash of the original file and our
  replacement lines. They quote no SDK source.
- `fw/qa/stubs/` holds small stand-in headers with the SDK's type and function names, so the fuzzers
  can compile our code on a PC.
- The documents describe the behaviour of the clock and its protocols in our own words, for
  interoperability.
