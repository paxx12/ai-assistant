# SPDX-License-Identifier: CC-BY-NC-ND-4.0
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12
#
# A host plugin for the tests: the filament of each tool from a Klipper object.


def register(ctx):
    ctx.query_objects(filament_detect=None)

    def filament(st, index):
        info = (st.get("filament_detect") or {}).get("info") or []
        if index >= len(info):
            return {}
        t = info[index]
        return {"vendor": t.get("VENDOR"), "type": t.get("MAIN_TYPE"),
                "summary": f"{t.get('VENDOR')} {t.get('MAIN_TYPE')}",
                "hotend_range": [t.get("HOTEND_MIN_TEMP"), t.get("HOTEND_MAX_TEMP")]}
    ctx.filament(filament)
