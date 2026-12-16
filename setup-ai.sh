#!/bin/sh
set -eu
cd "$(dirname "$0")"
project_dir=$(pwd)
data_dir=${RASPI_DATA:-"$project_dir/lectures"}
mkdir -p tools "$data_dir/models"
data_dir=$(cd "$data_dir" && pwd)
if [ ! -d tools/whisper.cpp ]; then
  git clone https://github.com/ggml-org/whisper.cpp.git tools/whisper.cpp
fi
if [ ! -d tools/llama.cpp ]; then
  git clone https://github.com/ggml-org/llama.cpp.git tools/llama.cpp
fi
cmake -S tools/whisper.cpp -B tools/whisper.cpp/build -DCMAKE_BUILD_TYPE=Release
cmake --build tools/whisper.cpp/build --config Release -j 2 --target whisper-cli
cmake -S tools/llama.cpp -B tools/llama.cpp/build -DCMAKE_BUILD_TYPE=Release
cmake --build tools/llama.cpp/build --config Release -j 2 --target llama-server
if [ ! -s "$data_dir/models/ggml-base.bin" ]; then
  (cd tools/whisper.cpp && sh models/download-ggml-model.sh base "$data_dir/models")
fi
printf '%s\n' 'AI 준비 완료. python3 lecture.py 를 실행하세요.'
