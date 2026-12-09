"""本机监护偏好与权威当前报警的聚焦选择；不修改报警本身。"""
from __future__ import annotations

ALARM_TYPES = {
    'alarmSensorFall': '传感器脱落', 'alarmLeftBed': '离床',
    'alarmHeartRateFast': '心率过速', 'alarmHeartRateSlow': '心率过缓',
    'alarmBreathRateFast': '呼吸过速', 'alarmBreathRateSlow': '呼吸过缓',
    'alarmBreathRatePause': '呼吸暂停', 'alarmBodymove': '频繁体动',
    'alarmNoBodymove': '无体动', 'alarmNoTurnOver': '久未翻身',
    'alarmSitup': '坐起', 'alarmOnBed': '在床',
}


class AttentionPolicy:
    def __init__(self, settings):
        for name in ('call_auto', 'sleep_auto', 'default_audio'):
            setattr(self, name, str(settings.value('attention/' + name, False)).lower() in ('1', 'true'))
        saved = settings.value('attention/types', None)
        self.types = set(ALARM_TYPES) if saved is None else set(saved if isinstance(saved, list) else [saved]) & set(ALARM_TYPES)
        if self.sleep_auto and not self.types:
            # 旧版本允许“总开关开着但一个类型都没选”（开了也不会放大）；现在统一为关闭并保存
            self.sleep_auto = False
            settings.setValue('attention/sleep_auto', False)

    def save(self, settings):
        for name in ('call_auto', 'sleep_auto', 'default_audio'):
            settings.setValue('attention/' + name, getattr(self, name))
        settings.setValue('attention/types', sorted(self.types))

    def events(self, snapshots, owned):
        """返回全部符合自动播放设置的当前事件，不裁掉其他床位。"""
        candidates = []
        for bed_id, snapshot in snapshots.items():
            if bed_id not in owned or not isinstance(snapshot, dict):
                continue
            events = snapshot.get('focus_events')
            if not isinstance(events, list):
                continue
            for raw in events:
                if not isinstance(raw, dict):
                    continue
                kind, alarm_type = raw.get('kind'), raw.get('type', '')
                if not isinstance(kind, str) or not isinstance(alarm_type, str):
                    continue
                eligible = self.call_auto and kind in ('call', 'room_call') or (
                    self.sleep_auto and kind == 'bed_band' and alarm_type in self.types)
                at, identity = raw.get('occurred_at'), raw.get('event_id')
                if not eligible or type(at) is not int or at <= 0 or type(identity) is not int or identity <= 0:
                    continue
                reason = ALARM_TYPES.get(alarm_type, '床带报警') if kind == 'bed_band' else (
                    '卫生间呼叫' if kind == 'room_call' else '床头呼叫')
                candidates.append(dict(bed_id=bed_id, key=(kind, identity, bed_id), type=alarm_type,
                                       reason=reason, order=(at, identity, kind, bed_id)))
        return sorted(candidates, key=lambda e: e['order'])

    def latest(self, snapshots, owned):
        candidates = self.events(snapshots, owned)
        return candidates[-1] if candidates else None
