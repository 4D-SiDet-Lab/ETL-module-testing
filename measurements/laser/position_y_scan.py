import os
import sys
import numpy as np
import glob
from motion_safety import TRAVEL_MAX_MM

n_scan_pixels = 11
start = 48.55-(0 * 1.3) # n_scan_pixels*1.3 # 48.2-12*1.4
end = 50.55-(0 * 1.3) # start - n_scan_pixels*1.3
step = 0.1
date = 'Sep23'
n_scan_pixels = (end-start)/step
ranges = np.arange(start, end, step)
print(ranges)

for pos_y in ranges:
    if not 0 <= pos_y < TRAVEL_MAX_MM[1]:
        print(f"Position {pos_y} is outside 0 <= Y < {TRAVEL_MAX_MM[1]:g} mm!! You might break something!")
        break
#for filename in glob.glob("./laser_self_trigger/Sep08/Ext_doublePulse_125ns_offset20_230V_tune91_r*"):
    row = 4 # int(5 + abs(start-pos_y) // 1.4) # 4 - ((pos_y-start) // 1.4 - 1)
    col = 15
    print(row, col)
    command = f"python3 dy_laser_self_trigger_standalone_v12.py   --kcu 192.168.0.10   --rb 0   --module 1   --moduleid 667   --etroc-pos 1   --dac-mode baseline-offset --baseline-yaml /home/daq/timing_daq/module_test_sw/results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml   --l1a-delay 36   --pixel-mode selected  --max-events 20000  --read-interval 0.002  --event-target-source event_cnt   --print-every 10   --monitor-every 10 --dac-offset 20 --output-dir laser_self_trigger/{date}/Ext_doublePulse_125ns_offset20_230V_tune91_r{row}c{col}_{pos_y}mm_selected --row {row} --col {col} --move {pos_y}"
    os.system(command)
    cd = f"cd ./laser_self_trigger/{date}/Ext_doublePulse_125ns_offset20_230V_tune91_r{row}c{col}_{pos_y}mm_selected"
    analysis = f"python3 ../../l1diff0_check_final_with_deltatot_update.py events.root --require-selected-pixel --row {row} --col {col} --pulse-gap-ns 125 --fit-bins 19 --cal-lo 160 --cal-hi 200 --tot-lo 0 --tot-hi 300 --toa-lo 0 --toa-hi 1000 --max-delta-tot 5;"
    os.system(cd + ";" + analysis)
    os.system("cd -")
    # command = f"python3 ../../l1diff0_check_final_with_deltatot_update.py events.root --require-selected-pixel --row {row} --col {col} --pulse-gap-ns 125 --fit-bins 19 --cal-lo 160 --cal-hi 200 --tot-lo 0 --tot-hi 300 --toa-lo 0 --toa-hi 1000 --max-delta-tot 5; cd -;"
    # os.system(command)


