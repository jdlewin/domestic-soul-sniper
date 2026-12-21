# Library master list — NAS inventory and cleanup

A generated snapshot of the photo catalog.
Regenerate it with `photo catalog report --out report.md`; do not edit it by hand.

Scope: whole catalog (all sources).

## Snapshot history

Append-only: one row per published snapshot, newest first. 'Hashed this batch' is the increase since the previous row; '% of total library' is confirmed duplicate GB ÷ total library GB.

| snapshot | hashed this batch | hashed candidates | duplicate GB confirmed | % of total library | GB freed |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2026-12-21 · batch 109 (17:25 EST) | 111,167 | 112,379 / 289,778 | 1,263.41 GB so far | 42.64% | 0.00 GB |
| 2026-12-19 · batch 1 (18:57 EST) | 1,004 | 1,212 / 289,778 | 347.44 GB so far | 11.73% | 0.00 GB |
| 2026-12-18 · pilot | 208 | 208 / 289,778 | 9.41 GB so far | 0.32% | 0.00 GB |

## Totals

| measure | value |
| --- | ---: |
| files | 358,268 |
| GB | 2,962.63 |
| images | 334,805 |
| videos | 12,140 |
| other files | 11,323 |
| folder-months | 3,987 |

### By format

Top 20 of 51 formats by size; the rest are summed in the last row.

| format | files | GB |
| --- | ---: | ---: |
| mov | 10,481 | 1,231.68 |
| cr2 | 23,045 | 534.14 |
| jpg | 245,093 | 460.45 |
| dng | 6,270 | 173.98 |
| nef | 26,574 | 151.50 |
| raf | 3,256 | 149.35 |
| tif | 1,525 | 82.97 |
| mp4 | 1,376 | 69.73 |
| heic | 15,038 | 30.06 |
| mts | 170 | 21.79 |
| rw2 | 1,485 | 19.37 |
| png | 11,569 | 15.76 |
| m4v | 67 | 9.00 |
| psd | 752 | 7.44 |
| zip | 1 | 2.15 |
| crw | 163 | 1.12 |
| avi | 1 | 0.73 |
| raw | 27 | 0.56 |
| wmv | 30 | 0.27 |
| 3gp | 15 | 0.17 |
| (other formats) | 11,330 | 0.42 |

## Top 20 folder-months by size

Duplicate-reclaimable GB counts confirmed sha256 matches only (112,379 of 289,778 candidate files hashed so far), so treat it as a floor.

| folder-month | source | folder | files | images | GB | duplicate-reclaimable GB |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| (unknown month) | Unprocessed Photos | 1969/0001-12-iron_dragon | 5,107 | 3,922 | 174.45 | 0.05 |
| 2014-03 | Unprocessed Photos | 2014/2014-03 | 11,966 | 11,765 | 84.48 | 72.81 |
| 2009-09 | Unprocessed Photos | 2009/2009-09 | 1,776 | 1,603 | 77.66 | 55.18 |
| 2009-10 | Unprocessed Photos | 2009/2009-10 | 1,976 | 1,888 | 67.88 | 44.74 |
| 2013-09 | Unprocessed Photos | 2013/2013-09 | 6,642 | 6,561 | 67.15 | 44.38 |
| 2011-06 | Unprocessed Photos | 2011/2011-06 | 3,162 | 3,101 | 66.63 | 44.65 |
| 2019-09 | Unprocessed Photos | 2019/2019-09 | 2,161 | 2,158 | 61.51 | 0.00 |
| 2021-10 | Unprocessed Photos | 2021/10 | 1,931 | 1,906 | 51.18 | 0.00 |
| 2009-06 | Unprocessed Photos | 2009/2009-06 | 2,230 | 2,172 | 40.11 | 20.44 |
| 2021-03 | Unprocessed Photos | 2021/03 | 1,146 | 1,029 | 38.74 | 0.02 |
| 2016-10 | Unprocessed Photos | 2016/2016-10 | 722 | 616 | 36.52 | 35.26 |
| 2021-07 | Unprocessed Photos | 2021/07 | 1,855 | 1,796 | 30.46 | 0.00 |
| (unknown month) | Unprocessed Photos | 2019/2019-zulu | 5,199 | 5,042 | 30.30 | 0.01 |
| 2013-03 | Unprocessed Photos | 2013/2013-03 | 2,236 | 2,178 | 26.24 | 18.80 |
| 2017-07 | Unprocessed Photos | 2017/2017-zulu/2017-07 | 1,292 | 1,180 | 25.95 | 22.76 |
| 2015-05 | Unprocessed Photos | 2015/2015-05 | 3,342 | 3,196 | 25.37 | 10.55 |
| 2013-07 | Unprocessed Photos | 2013/2013-07 | 3,647 | 3,554 | 24.73 | 14.23 |
| 2017-06 | Unprocessed Photos | 2017/2017-06 | 3,404 | 3,219 | 24.54 | 16.80 |
| 2014-05 | Unprocessed Photos | 2014/2014-05 | 3,610 | 3,414 | 23.66 | 10.30 |
| 2014-04 | Unprocessed Photos | 2014/2014-04 | 4,339 | 4,033 | 23.03 | 12.49 |

## Top 20 folder-months by image count

| folder-month | source | folder | files | images | GB | duplicate-reclaimable GB |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| 2014-03 | Unprocessed Photos | 2014/2014-03 | 11,966 | 11,765 | 84.48 | 72.81 |
| 2013-09 | Unprocessed Photos | 2013/2013-09 | 6,642 | 6,561 | 67.15 | 44.38 |
| 2013-04 | Unprocessed Photos | 2013/2013-04 | 5,930 | 5,708 | 11.78 | 5.90 |
| (unknown month) | Unprocessed Photos | Mommy Flickr Backup | 11,048 | 5,524 | 8.85 | 3.08 |
| (unknown month) | Unprocessed Photos | 2019/January | 5,486 | 5,486 | 8.79 | 0.18 |
| (unknown month) | Unprocessed Photos | 2019/2019-zulu | 5,199 | 5,042 | 30.30 | 0.01 |
| (unknown month) | Unprocessed Photos | 2008/2008-12-tango | 4,966 | 4,965 | 12.81 | 4.78 |
| (unknown month) | Unprocessed Photos | 2007/2007-03-tango | 4,683 | 4,683 | 5.61 | 3.26 |
| 2014-04 | Unprocessed Photos | 2014/2014-04 | 4,339 | 4,033 | 23.03 | 12.49 |
| (unknown month) | Unprocessed Photos | 1969/0001-12-iron_dragon | 5,107 | 3,922 | 174.45 | 0.05 |
| (unknown month) | Unprocessed Photos | 2012/2012-03-iron_dragon-tango | 3,898 | 3,891 | 19.87 | 18.43 |
| (unknown month) | Unprocessed Photos | 2012/2012-03-iron_dragon | 3,897 | 3,890 | 19.87 | 6.62 |
| 2015-04 | Unprocessed Photos | 2015/2015-04 | 3,923 | 3,737 | 19.46 | 7.58 |
| 2013-07 | Unprocessed Photos | 2013/2013-07 | 3,647 | 3,554 | 24.73 | 14.23 |
| 2013-06 | Unprocessed Photos | 2013/2013-06 | 3,570 | 3,541 | 16.79 | 6.32 |
| 2014-05 | Unprocessed Photos | 2014/2014-05 | 3,610 | 3,414 | 23.66 | 10.30 |
| 2014-02 | Unprocessed Photos | 2014/2014-02 | 3,445 | 3,286 | 18.14 | 12.52 |
| 2013-05 | Unprocessed Photos | 2013/2013-05 | 3,408 | 3,223 | 13.57 | 9.87 |
| 2017-06 | Unprocessed Photos | 2017/2017-06 | 3,404 | 3,219 | 24.54 | 16.80 |
| (unknown month) | Unprocessed Photos | 2012/March | 3,205 | 3,205 | 3.36 | 1.93 |

## Progress

- [x] Inventoried — 358,268 files in the catalog, 42 of 42 scan chunks completed.
- [ ] Hashed — 112,379 of 289,778 duplicate-candidate files have a fingerprint (34,005 exact duplicate groups found).
- [ ] Sessionized — 0 files linked to a session.
- [ ] Culled — not tracked in the catalog yet.
- [ ] Exported — not tracked in the catalog yet.
- [ ] Purged — not tracked in the catalog yet; nothing has been deleted.

Nothing in this report moves, renames, tags or deletes an original.
