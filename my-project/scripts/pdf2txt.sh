#!/usr/bin/env bash
# PDF -> TXT, page by page.
# For each page: if the PDF already has a text layer, take the text directly
# (fast and exact); otherwise render the page to PNG and OCR it with tesseract.
#
# Usage: scripts/pdf2txt.sh <file.pdf> [lang] [dpi] [mode]
#   lang: tesseract languages, e.g. eng, ukr, ukr+eng (default: eng)
#   dpi:  render resolution for OCR (default: 300)
#   mode: auto (default) = text layer when present, OCR otherwise
#         ocr            = always render to PNG and OCR every page
# Output: output/<pdf-name>/txt/page-NNNN.txt, png/page-NNNN.png (OCR'd pages),
#         output/<pdf-name>/<pdf-name>.txt (all pages combined)
# Prints "PROGRESS <done>/<total>" after each page.
# Exits non-zero if the PDF can't be read or no page produced text.
set -euo pipefail

pdf="${1:?Usage: $0 <file.pdf> [lang] [dpi] [auto|ocr]}"
lang="${2:-eng}"
dpi="${3:-300}"
mode="${4:-auto}"
MIN_WORDS=15   # fewer words than this on a page = treat it as scanned and OCR it

[[ -f "$pdf" ]] || { echo "ERROR: file not found: $pdf" >&2; exit 1; }
[[ "$dpi" =~ ^[0-9]{2,3}$ ]] || { echo "ERROR: dpi must be a number like 300" >&2; exit 1; }
[[ "$mode" == auto || "$mode" == ocr ]] || { echo "ERROR: mode must be auto or ocr" >&2; exit 1; }
for t in pdfinfo pdftotext pdftoppm tesseract; do
  command -v "$t" >/dev/null || {
    echo "ERROR: $t not installed (macOS: brew install poppler tesseract; Ubuntu: apt install poppler-utils tesseract-ocr)" >&2
    exit 1
  }
done

root="$(cd "$(dirname "$0")/.." && pwd)"
name="$(basename "${pdf%.*}")"
[[ "$name" =~ [[:alnum:]] ]] || { echo "ERROR: file name must contain a letter or digit" >&2; exit 1; }
out="$root/output/$name"
# Start clean so pages from an earlier PDF with the same name never mix in.
rm -rf "$out/png" "$out/txt"
mkdir -p "$out/png" "$out/txt"

pages="$(pdfinfo "$pdf" 2>/dev/null | awk '/^Pages:/ {print $2}' || true)"
[[ "$pages" =~ ^[0-9]+$ && "$pages" -gt 0 ]] || { echo "ERROR: can't read the PDF (damaged or password-protected?)" >&2; exit 1; }
echo "PDF has $pages page(s); mode: $mode, OCR language: $lang"

text_pages=0
ocr_pages=0
failed_pages=0
for ((i = 1; i <= pages; i++)); do
  n="$(printf '%04d' "$i")"
  txt="$out/txt/page-$n.txt"
  words=0
  if [[ "$mode" == auto ]] && pdftotext -q -f "$i" -l "$i" -layout "$pdf" "$txt"; then
    words="$(wc -w < "$txt" | tr -d ' ')"
  fi
  if [[ "$words" -ge "$MIN_WORDS" ]]; then
    text_pages=$((text_pages + 1))
  else
    png="$out/png/page-$n"
    if pdftoppm -q -f "$i" -l "$i" -r "$dpi" -png -singlefile "$pdf" "$png" \
       && err="$(tesseract "$png.png" "${txt%.txt}" -l "$lang" 2>&1)"; then
      ocr_pages=$((ocr_pages + 1))
    else
      failed_pages=$((failed_pages + 1))
      echo "WARNING: page $i failed: $(tail -n 2 <<<"${err:-render failed}" | tr '\n' ' ')" >&2
      : > "$txt"
    fi
  fi
  echo "PROGRESS $i/$pages"
done

[[ $((text_pages + ocr_pages)) -gt 0 ]] || {
  echo "ERROR: no page produced text (is language '$lang' installed? see: tesseract --list-langs)" >&2
  exit 1
}

combined="$out/$name.txt"
: > "$combined"
for txt in "$out"/txt/page-*.txt; do   # zero-padded names sort correctly
  printf '===== %s =====\n' "$(basename "${txt%.txt}")" >> "$combined"
  cat "$txt" >> "$combined"
  printf '\n' >> "$combined"
done

echo "Done: $pages pages ($text_pages from text layer, $ocr_pages OCR, $failed_pages failed), $(wc -w < "$combined" | tr -d ' ') words"
echo "Combined: $combined"
