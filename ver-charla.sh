#!/bin/bash
# Muestra las charlas con Beto como un diálogo, desde el registro de la Pi
# (se guarda 7 días). Se corre en la compu:
#     bash ver-charla.sh                 # hoy
#     bash ver-charla.sh yesterday       # desde ayer
#     bash ver-charla.sh "-3 days"       # los últimos 3 días
#     bash ver-charla.sh 2026-11-27      # desde ese día
set -euo pipefail
DESDE=${1:-today}
ssh "${PI:-pi}" "journalctl -u asistente-charla --since '$DESDE' -o short-iso --no-pager" | awk '
  # Cada línea del registro empieza con la fecha y hora: la guardamos.
  { split($1, f, "T"); hora = substr(f[2], 1, 5); dia = f[1] }
  /conexión cerrada/ { if (quien) print ""; quien = ""; next }
  /🔧/ {   # lo que Beto hizo (mandar un mensaje, poner la radio...)
    sub(/.*🔧 ?/, ""); if (quien) print ""; print "       [" $0 "]"; quien = ""; next
  }
  /👵|🤖/ {
    q = /👵/ ? "Ella" : "Beto"
    sub(/.*(👵|🤖) ?/, "")
    if (dia != ultimo_dia) { if (quien) print ""; print "\n=== " dia " ==="; ultimo_dia = dia; quien = "" }
    if (q != quien) { if (quien) print ""; printf "%s  %s: ", hora, q; quien = q }
    printf "%s", $0
  }
  END { if (quien) print "" }'
