#!/system/bin/sh
# pinch.sh <x1> <y1> <x2> <y2> <tx1> <ty1> <tx2> <ty2> [SW] [SH] [STEPS]
#
# 两指分别从 (x1,y1)/(x2,y2) 滑到 (tx1,ty1)/(tx2,ty2)。
# 起点靠内、终点靠外 = 张开 = 视野缩小（拉远镜头）；
# 反过来就是放大。
#
# 为什么用 sendevent 而不是 `input`：`input` 只支持单指，做不了多指手势。
# 为什么用 sendevent 而不是 minitouch：minitouch 是注入工具，腾讯 ACE 会查，
# 而 sendevent 只是往 /dev/input/event2 写标准触摸事件，和真手指的事件流一样。
#
# 设备：三星 SM-G9500（dreamqlte）的触摸屏是 /dev/input/event2（sec_touchscreen），
# 坐标范围 0~4095，需要从屏幕像素换算。别用 event1，那是 meta_event，写进去没反应。
#
# 用法（横屏 2220x1080 把镜头缩到最远）：
#   su -c 'sh tools/pinch.sh 800 400 1420 680 400 250 1820 830 2220 1080 12'

DEV=/dev/input/event2
SW=${9:-2220}; SH=${10:-1080}; STEPS=${11:-12}

cv() { echo $(( $1 * 4095 / $2 )); }
X1=$(cv $1 $SW);  Y1=$(cv $2 $SH)
X2=$(cv $3 $SW);  Y2=$(cv $4 $SH)
TX1=$(cv $5 $SW); TY1=$(cv $6 $SH)
TX2=$(cv $7 $SW); TY2=$(cv $8 $SH)

# 先把可能残留的手指状态清干净
sendevent $DEV 3 47 0; sendevent $DEV 3 57 -1
sendevent $DEV 3 47 1; sendevent $DEV 3 57 -1
sendevent $DEV 0 0 0

# 两指同时按下
sendevent $DEV 3 47 0; sendevent $DEV 3 57 100; sendevent $DEV 3 53 $X1;  sendevent $DEV 3 54 $Y1;  sendevent $DEV 3 58 60
sendevent $DEV 3 47 1; sendevent $DEV 3 57 101; sendevent $DEV 3 53 $X2;  sendevent $DEV 3 54 $Y2;  sendevent $DEV 3 58 60
sendevent $DEV 1 330 1
sendevent $DEV 0 0 0

i=1
while [ $i -le $STEPS ]; do
  CX1=$(( X1 + (TX1 - X1) * i / STEPS )); CY1=$(( Y1 + (TY1 - Y1) * i / STEPS ))
  CX2=$(( X2 + (TX2 - X2) * i / STEPS )); CY2=$(( Y2 + (TY2 - Y2) * i / STEPS ))
  sendevent $DEV 3 47 0; sendevent $DEV 3 53 $CX1; sendevent $DEV 3 54 $CY1
  sendevent $DEV 3 47 1; sendevent $DEV 3 53 $CX2; sendevent $DEV 3 54 $CY2
  sendevent $DEV 0 0 0
  i=$((i+1))
done

# 两指同时抬起
sendevent $DEV 3 47 0; sendevent $DEV 3 57 -1
sendevent $DEV 3 47 1; sendevent $DEV 3 57 -1
sendevent $DEV 1 330 0
sendevent $DEV 0 0 0
