"""Availability windows shared by the ground-station bench and installed radio."""
import math


WINDOWS_KEY = "rf_station_windows"


def station_windows(values, station_count):
    """Rows are [station number, start s, end s]; unlisted stations are unrestricted."""
    rows = values.get(WINDOWS_KEY, ())
    if not isinstance(rows, (list, tuple)):
        raise ValueError("地面站可用窗口须为逐站时间区间表")
    windows = [[] for _ in range(station_count)]
    for row in rows:
        if (not isinstance(row, (list, tuple)) or len(row) != 3
                or not all(type(value) in (int, float) and math.isfinite(value) for value in row)
                or row[0] != int(row[0]) or not 1 <= row[0] <= station_count
                or not 0 <= row[1] < row[2]):
            raise ValueError("窗口须引用已配置的站号，且结束时间大于非负的开始时间")
        windows[int(row[0]) - 1].append((row[1], row[2]))
    return tuple(tuple(intervals) for intervals in windows)


def station_availability(windows, seconds):
    return tuple(not intervals or any(start <= seconds < end for start, end in intervals)
                 for intervals in windows)
