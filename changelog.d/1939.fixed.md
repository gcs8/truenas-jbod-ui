Derived the Connections bay map lane and chip minimums from each rendered
layout's column count, divider spacing, and bay label width instead of
matching top-loader enclosures only. Kept the inspector at least 300 px wide
on desktop, allowed wide bay maps to scroll locally at 390 px while keeping
24 px tap targets, and added a Playwright overflow guard covering 60-bay
top-loader, 14-column 2- and 3-digit, and 24-column layouts, see #1785.
