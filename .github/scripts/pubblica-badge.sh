#!/usr/bin/env bash
# Pubblica i badge del README sul branch "badges" (un file SVG per badge).
# Servono file nel repo perché shields.io non può leggere i repo privati.
#
# Uso: pubblica-badge.sh nome=percentuale ...     es. coverage-backend=64.7
# Il badge "versione" si aggiorna sempre, dall'ultimo tag vX.Y.Z.
# Una percentuale vuota (test non eseguiti, es. push di un tag) lascia il badge com'è.
set -euo pipefail

out=$(mktemp -d)
if git fetch -q --depth=1 origin badges 2>/dev/null; then
  git worktree add -q --detach "$out" FETCH_HEAD
else
  git worktree add -q --orphan -b badges "$out"
fi

# In shields.io "-" e "_" sono separatori: nel testo vanno raddoppiati.
testo() { local t=${1//-/--}; t=${t//_/__}; echo "${t// /%20}"; }
badge() { # file etichetta valore colore
  curl -fsS --retry 3 -o "$out/$1.svg" "https://img.shields.io/badge/$(testo "$2")-$(testo "$3")-$4"
}

for voce in "$@"; do
  nome=${voce%%=*}; valore=${voce#*=}
  [ -n "$valore" ] || continue
  n=$(LC_ALL=C printf '%.0f' "$valore")
  if   [ "$n" -ge 90 ]; then colore=brightgreen
  elif [ "$n" -ge 75 ]; then colore=green
  elif [ "$n" -ge 60 ]; then colore=yellowgreen
  elif [ "$n" -ge 40 ]; then colore=yellow
  elif [ "$n" -ge 20 ]; then colore=orange
  else colore=red; fi
  badge "$nome" "${nome//-/ }" "$n%25" "$colore"
done

versione=$(git ls-remote --tags --refs origin 'v*' | sed 's#.*refs/tags/##' | sort -V | tail -1)
[ -z "$versione" ] || badge versione versione "$versione" blue

cd "$out"
git add -A
if git diff --cached --quiet; then echo "Badge già aggiornati."; exit 0; fi
git -c user.name='github-actions[bot]' -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
  commit -qm "Badge aggiornati"
git push -q origin HEAD:refs/heads/badges
