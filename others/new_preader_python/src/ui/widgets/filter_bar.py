"""统一筛选栏（N2 / P2.23；HOTFIX-UI03 扩展 ``type`` / ``data``）。

把「搜索框 + 多条件控件 + 清除 + 条件摘要 + 变更消息」收敛为一个组件，
``get_filters()`` 返回可直接参与 ``make_cache_key()`` 的稳定字典。

字段声明支持 ``type``（``input`` / ``select`` / ``radio`` / ``checkbox`` 等）与
``data``（数组、字典或标量，承载控件可选值）。控件实现集中在
``FILTER_CONTROLS`` 注册表，新增类型只需 ``register_filter_control()``。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, ClassVar, Dict, Iterable, Sequence, Tuple

from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Button, Checkbox, Input, RadioButton, RadioSet, Select, Static


@dataclass(frozen=True)
class FilterOption:
    """控件单个候选项：提交值 + 显示文案。"""

    value: str
    label: str


@dataclass(frozen=True)
class FilterField:
    key: str
    label: str
    placeholder: str = ""
    type: str = "input"
    data: Tuple[FilterOption, ...] = ()
    default: str = ""


def normalize_field_data(data: Any) -> Tuple[FilterOption, ...]:
    """把标量 / 数组 / 字典统一成 ``FilterOption`` 元组（纯函数）。

    - ``["txt", "epub"]`` 或 ``[("txt", "TXT"), ...]``：数组，值可带显示文案；
    - ``{"txt": "TXT", "epub": "EPUB"}``：字典，键为提交值，值为显示文案；
    - ``[{"value": "txt", "label": "TXT"}]``：字典数组，显式指定值/文案；
    - 其它标量：视为单个候选项。
    """
    if data is None:
        return ()
    if isinstance(data, str) or not isinstance(data, (dict, list, tuple, set, frozenset)):
        return (FilterOption(str(data), str(data)),)
    if isinstance(data, dict):
        return tuple(FilterOption(str(value), str(label)) for value, label in data.items())
    options = []
    for item in data:
        if isinstance(item, dict):
            value = item.get("value", item.get("label", ""))
            label = item.get("label", value)
            options.append(FilterOption(str(value), str(label)))
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            options.append(FilterOption(str(item[0]), str(item[1])))
        else:
            options.append(FilterOption(str(item), str(item)))
    return tuple(options)


def normalize_fields(fields: Iterable[Any], default_type: str = "input",
                     default_data: Any = None) -> Sequence[FilterField]:
    """允许传字符串 / dict / ``FilterField``，统一成对象（纯函数）。

    ``default_type`` / ``default_data`` 是 ``FilterBar`` 的构造参数，
    给未显式声明 ``type`` / ``data`` 的字段提供默认值。
    """
    if default_type not in FILTER_CONTROLS:
        raise ValueError(f"不支持的筛选字段类型: {default_type!r}")
    result = []
    for field in fields:
        if isinstance(field, FilterField):
            item = field
        elif isinstance(field, str):
            item = FilterField(field, field, type=default_type,
                               data=normalize_field_data(default_data),
                               default=str(default_data) if isinstance(default_data, str) else "")
        elif isinstance(field, dict):
            field_type = str(field.get("type", default_type))
            raw_data = field["data"] if "data" in field else default_data
            default = str(field.get("default", "") or "")
            options = normalize_field_data(raw_data)
            if field_type == "input" and isinstance(raw_data, str):
                # input 的标量 data 语义是初始值，不是候选项列表。
                default, options = default or raw_data, ()
            item = FilterField(
                str(field["key"]),
                str(field.get("label", field["key"])),
                str(field.get("placeholder", "")),
                field_type,
                options,
                default,
            )
        else:
            raise TypeError(f"不支持的筛选字段: {field!r}")
        if item.type not in FILTER_CONTROLS:
            raise ValueError(f"不支持的筛选字段类型: {item.type!r}")
        result.append(item)
    return tuple(result)


def decode_multi_value(value: Any) -> Tuple[str, ...]:
    """把 JSON 数组 / 逗号串 / 字典 / 数组解成多值元组（纯函数）。"""
    if value is None or value == "":
        return ()
    parsed: Any = value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            parsed = [part for part in value.replace("，", ",").split(",") if part]
    if isinstance(parsed, dict):
        return tuple(str(key) for key, enabled in parsed.items() if enabled)
    if isinstance(parsed, (list, tuple, set, frozenset)):
        return tuple(str(item) for item in parsed)
    return (str(parsed),)


def encode_filter_value(field: FilterField, raw: Any) -> str:
    """把任意控件值编码为可参与缓存 key 的稳定字符串（纯函数）。

    ``checkbox`` 按字段声明顺序输出 JSON 数组，其余类型输出标量字符串。
    """
    if field.type == "checkbox":
        values = decode_multi_value(raw)
        allowed = [option.value for option in field.data]
        if allowed:
            values = tuple(value for value in allowed if value in values)
        else:
            values = tuple(dict.fromkeys(values))
        return json.dumps(list(values), ensure_ascii=False, separators=(",", ":")) if values else ""
    if isinstance(raw, (list, tuple, set, frozenset)):
        raw = next(iter(raw), "")
    return "" if raw is None or raw is False else str(raw)


def filter_signature(filters: Dict[str, str]) -> str:
    """生成稳定、可序列化的条件摘要（纯函数）。"""
    return "; ".join(f"{key}={value}" for key, value in sorted(filters.items()) if value)


class FiltersChanged(Message):
    def __init__(self, filters: Dict[str, str]) -> None:
        super().__init__()
        self.filters = dict(filters)


def _widget_id(field: FilterField) -> str:
    return f"filter-{field.key}"


class FilterControl:
    """一种筛选控件的「组合 / 读取 / 回填」；新增类型实现本接口并注册即可。"""

    type: ClassVar[str] = ""

    def compose(self, field: FilterField) -> Widget:
        raise NotImplementedError

    def read(self, field: FilterField, widget: Widget) -> Any:
        raise NotImplementedError

    def write(self, field: FilterField, widget: Widget, value: str,
              owner: "FilterBar") -> None:
        raise NotImplementedError


class InputControl(FilterControl):
    type = "input"

    def compose(self, field: FilterField) -> Widget:
        return Input(placeholder=field.placeholder or field.label,
                     value=field.default, id=_widget_id(field), name=field.key)

    def read(self, field: FilterField, widget: Widget) -> Any:
        return widget.value

    def write(self, field: FilterField, widget: Widget, value: str,
              owner: "FilterBar") -> None:
        widget.value = value


class SelectControl(FilterControl):
    type = "select"

    def compose(self, field: FilterField) -> Widget:
        return Select(options=[(option.label, option.value) for option in field.data],
                      prompt=field.placeholder or field.label,
                      id=_widget_id(field), name=field.key)

    def read(self, field: FilterField, widget: Widget) -> Any:
        value = widget.value
        return value if isinstance(value, str) else ""

    def write(self, field: FilterField, widget: Widget, value: str,
              owner: "FilterBar") -> None:
        if value in [option.value for option in field.data]:
            widget.value = value
        else:
            # Textual 8.2.7 的空白选中项是 Select.NULL，clear() 是公开入口。
            widget.clear()


class RadioControl(FilterControl):
    type = "radio"

    def compose(self, field: FilterField) -> Widget:
        buttons = [RadioButton(option.label, name=option.value,
                               id=f"{_widget_id(field)}-opt-{index}")
                   for index, option in enumerate(field.data)]
        return RadioSet(*buttons, id=_widget_id(field), name=field.key)

    def read(self, field: FilterField, widget: Widget) -> Any:
        for button in widget.query(RadioButton):
            if button.value:
                return button.name or ""
        return ""

    def write(self, field: FilterField, widget: Widget, value: str,
              owner: "FilterBar") -> None:
        with owner.prevent(RadioButton.Changed, RadioSet.Changed):
            pressed = None
            for button in widget.query(RadioButton):
                button.value = bool(value) and button.name == value
                if button.value:
                    pressed = button
            # Textual 8.2.7 没有公开的清空选中项 API，同步内部指针避免焦点残留。
            widget._pressed_button = pressed


class CheckboxControl(FilterControl):
    type = "checkbox"

    def compose(self, field: FilterField) -> Widget:
        boxes = [Checkbox(option.label, name=option.value,
                          id=f"{_widget_id(field)}-opt-{index}")
                 for index, option in enumerate(field.data)]
        return Horizontal(*boxes, id=_widget_id(field), name=field.key,
                          classes="filter-option-group")

    def read(self, field: FilterField, widget: Widget) -> Any:
        return tuple(box.name for box in widget.query(Checkbox) if box.value and box.name)

    def write(self, field: FilterField, widget: Widget, value: str,
              owner: "FilterBar") -> None:
        selected = set(decode_multi_value(value))
        with owner.prevent(Checkbox.Changed):
            for box in widget.query(Checkbox):
                box.value = box.name in selected


FILTER_CONTROLS: Dict[str, FilterControl] = {}


def register_filter_control(control: FilterControl) -> None:
    """注册新的字段类型（扩展点，供后续 ``type`` 值使用）。"""
    if not control.type:
        raise ValueError("筛选控件必须声明 type")
    FILTER_CONTROLS[control.type] = control


for _control in (InputControl(), SelectControl(), RadioControl(), CheckboxControl()):
    register_filter_control(_control)


class FilterBar(Horizontal):
    """筛选条件控件与摘要；宿主可覆盖 ``on_filter_changed`` 或响应 ``FiltersChanged``。"""

    DEFAULT_CSS = """
    FilterBar { height: 3; margin: 0; padding: 0; }
    FilterBar Input { width: 65%; min-width:30; }
    FilterBar Button { width: auto; height: 3; margin: 0; padding: 0;}
    """

    def __init__(self, fields: Iterable[Any] = ("keyword",), *,
                 type: str = "input", data: Any = None, **kwargs: Any):
        super().__init__(**kwargs)
        self.fields = normalize_fields(fields, default_type=type, default_data=data)
        self._filters: Dict[str, str] = {
            field.key: encode_filter_value(field, field.default) for field in self.fields
        }
        self._applying = False

    def compose(self) -> ComposeResult:
        for field in self.fields:
            yield FILTER_CONTROLS[field.type].compose(field)
        yield Button("清除", id="filter-clear")
        # yield Static("", id="filter-summary")

    def on_mount(self) -> None:
        for field in self.fields:
            self._write_widget(field, self._filters[field.key])
        self._refresh_summary()

    def get_filters(self) -> Dict[str, str]:
        """稳定字符串字典，可直接参与 ``make_cache_key()`` / ``filter_signature()``。"""
        return dict(self._filters)

    def get_filter_values(self) -> Dict[str, Any]:
        """原生值字典：``checkbox`` 返回列表，其余返回字符串。"""
        return {
            field.key: (list(decode_multi_value(value)) if field.type == "checkbox" else value)
            for field, value in ((f, self._filters[f.key]) for f in self.fields)
        }

    def set_filters(self, filters: Dict[str, Any]) -> None:
        self._applying = True
        try:
            with self.prevent(Input.Changed, Select.Changed, RadioSet.Changed, Checkbox.Changed):
                for field in self.fields:
                    value = encode_filter_value(field, filters.get(field.key, "") or "")
                    self._filters[field.key] = value
                    self._write_widget(field, value)
        finally:
            self._applying = False
        self._emit_changed()

    def clear(self) -> None:
        self.set_filters({})

    def on_filter_changed(self, filters: Dict[str, str]) -> None:
        """可覆盖钩子：宿主用普通方法即可接收条件变化，不必依赖消息机制。"""

    def _emit_changed(self) -> None:
        """单一变更出口：摘要 + 钩子 + 消息，避免输入与设值两条路径各写一遍。"""
        self._refresh_summary()
        self.on_filter_changed(self.get_filters())
        if self.is_mounted:
            self.post_message(FiltersChanged(self._filters))

    def _refresh_summary(self) -> None:
        summary = filter_signature(self._filters)
        try:
            self.query_one("#filter-summary", Static).update(summary or "无条件")
        except Exception:
            pass

    def _field_for(self, widget: Widget) -> Any:
        key = widget.name or ""
        return next((field for field in self.fields if field.key == key), None)

    def _write_widget(self, field: FilterField, value: str) -> None:
        try:
            widget = self.query_one(f"#{_widget_id(field)}", Widget)
        except Exception:
            return
        with self.prevent(Input.Changed, Select.Changed, RadioSet.Changed, Checkbox.Changed):
            FILTER_CONTROLS[field.type].write(field, widget, value, self)

    def _handle_control_event(self, widget: Widget) -> None:
        if self._applying:
            return
        field = self._field_for(widget)
        if field is None:
            return
        raw = FILTER_CONTROLS[field.type].read(field, widget)
        self._filters[field.key] = encode_filter_value(field, raw)
        self._emit_changed()

    def on_input_changed(self, event: Input.Changed) -> None:
        self._handle_control_event(event.input)

    def on_select_changed(self, event: Select.Changed) -> None:
        self._handle_control_event(event.select)

    def on_radio_set_changed(self, event: RadioSet.Changed) -> None:
        self._handle_control_event(event.radio_set)

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        group = event.checkbox.parent
        if group is not None:
            self._handle_control_event(group)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "filter-clear":
            self.clear()
