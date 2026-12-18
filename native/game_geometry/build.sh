#!/bin/sh
set -eu
cd "$(dirname "$0")"
mkdir -p bin
flags="-std=c++20 -O2 -pthread -fno-fast-math -ffp-contract=off"
g++ $flags -DNDEBUG main.cpp -o bin/core
g++ $flags route.cpp -o bin/route
g++ $flags -Idualmc wrap.cpp -o bin/wrap
bin/wrap test
for src in tests/*.cpp; do
    g++ $flags "$src" -o bin/test
    bin/test
    echo "$src passed"
done
rm bin/test
cp views.txt bin/
cp dualmc/LICENSE bin/LICENSE.dualmc
