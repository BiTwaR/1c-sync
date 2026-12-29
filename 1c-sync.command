#!/bin/sh
# Чтобы окно Терминала осталось открытым при ошибке запуска из Finder.
sh "$(dirname "$0")/1c-sync" "$@"
result=$?
if [ "$result" -ne 0 ] && [ "$#" -eq 0 ]; then
    printf 'Нажмите Enter для выхода. '
    read -r answer
fi
exit "$result"
