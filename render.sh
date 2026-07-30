#!/bin/bash
# 课件视频渲染：静止 PPT + 录音 -> MP4
#   ./render.sh 第一天下午1            10fps / 1500k，约 7x 实时
#   ./render.sh 第一天下午1 5          更快更小
#   ./render.sh 第一天下午1 25 3000k   标准帧率（慢 4 倍，画面静止时肉眼无差别）
# 帧率是渲染耗时的唯一变量：VideoToolbox 在 3840x2880 下吞吐恒定约 26 帧/秒。
set -e
cd "$(dirname "$0")"
S=${1:?用法: ./render.sh <场次名> [fps=10] [码率=1500k]}
FPS=${2:-10}; BR=${3:-1500k}
LIST="中间文件/$S/slides.txt"
AUD="中间文件/$S.m4a"
OUT="成品/视频/$S.mp4"
[ -f "$LIST" ] || { echo "✗ 缺 $LIST，先跑：./build.py $S"; exit 1; }
[ -f "$AUD" ]  || { echo "✗ 缺 $AUD，先跑：./build.py $S"; exit 1; }
mkdir -p 成品/视频
# 精确按音频时长截断。concat 清单末尾必须重复一次末帧（ffmpeg 的已知要求），
# 只靠 -shortest 会多出几秒尾巴，这里用 -t 卡死。
DUR=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$AUD")
echo "▸ 渲染 $S  ${FPS}fps  $BR  时长 ${DUR}s"
ffmpeg -hide_banner -stats -loglevel error \
  -f concat -safe 0 -i "$LIST" -i "$AUD" \
  -vf fps=$FPS -c:v hevc_videotoolbox -b:v $BR -tag:v hvc1 -g $((FPS*10)) \
  -pix_fmt yuv420p -c:a aac -b:a 128k -movflags +faststart -t "$DUR" -y "$OUT"
V=$(ffprobe -v error -select_streams v -show_entries stream=duration,width,height -of csv=p=0 "$OUT")
echo "✓ $OUT  $(du -h "$OUT" | cut -f1)  视频轨: $V  (音频 ${DUR}s)"
