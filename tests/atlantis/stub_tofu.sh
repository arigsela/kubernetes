#!/bin/sh
# Stands in for OpenTofu: no providers and no cloud, only a record of each call.
[ "$1" = version ] && { echo "OpenTofu v1.12.3"; exit 0; }
echo "$*" >> /tmp/tofu-calls
if [ "$1" = plan ]; then
  out=
  for a in "$@"; do case "$a" in -out=*) out=${a#-out=} ;; esac; done
  next=
  for a in "$@"; do [ "$next" = 1 ] && out=$a; next=; [ "$a" = -out ] && next=1; done
  echo "Plan: 0 to add, 1 to change, 0 to destroy."
  [ -n "$out" ] && echo saved > "$out"
fi
if [ "$1" = apply ]; then
  for a in "$@"; do f=$a; done
  [ -f "$f" ] || { echo "no plan file $f"; exit 1; }
  echo "Apply complete! Resources: 0 added, 1 changed, 0 destroyed."
fi
exit 0
