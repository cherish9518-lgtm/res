#!/bin/sh
# state.json이 바뀌었으면 저장소에 기록한다. (워크플로가 부른다)
[ -f state.json ] || exit 0
git add state.json
git diff --cached --quiet && exit 0
git commit -q -m "상태 갱신 [skip ci]"
git push -q || { git pull -q --rebase && git push -q; }
