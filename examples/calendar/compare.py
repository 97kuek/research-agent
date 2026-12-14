"""グレゴリオ暦400年分から、平年とうるう年で月初が週末になる割合を比べる。"""

import argparse
from calendar import isleap, weekday
from pathlib import Path


def compare():
    groups = {"Common year": [], "Leap year": []}
    for year in range(2000, 2400):
        group = groups["Leap year" if isleap(year) else "Common year"]
        group.extend(weekday(year, month, 1) >= 5 for month in range(1, 13))
    return {label: (sum(days), len(days)) for label, days in groups.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="出力先の SVG ファイル")
    path = parser.parse_args().output
    rows = []
    for index, (name, (count, total)) in enumerate(compare().items()):
        y = 80 + index * 58
        percent = 100 * count / total
        print(f"{name}: {count}/{total} ({percent:.2f}%)")
        rows.append(f'<text x="20" y="{y}">{name}</text><rect x="145" y="{y-17}" width="{percent*3:.2f}" height="20" fill="#357665"/>'
                    f'<text x="245" y="{y}">{percent:.2f}% ({count}/{total})</text>')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="480" height="180" viewBox="0 0 480 180">'
                    '<rect width="480" height="180" fill="white"/><g font-family="sans-serif" fill="#233">'
                    '<text x="20" y="32" font-size="20">Months starting on a weekend, 2000–2399</text>'
                    + "".join(rows) + '</g></svg>\n', encoding="utf-8")


if __name__ == "__main__":
    main()
