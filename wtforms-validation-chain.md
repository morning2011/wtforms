# WTForms 校验链分析：转换错误、StopValidation 与执行顺序

> 分析对象：本仓库 `src/wtforms`（CHANGES.rst 当前为 3.3.3 "Unreleased"，基线提交 `0b12826`）。
> 所有结论都基于源码；与测试的对应关系在 §7 单独标注。
> 复现实验：`PYTHONPATH=src pytest -q --ignore=tests/validators/test_email.py` → `540 passed`（`tests/validators/test_email.py` 因未安装可选的 `email_validator` 无法收集）。

---

## 0. 源码地图

| 主题 | 位置 |
| --- | --- |
| 字段处理 / 校验 / 钩子 | `src/wtforms/fields/core.py` |
| 表单级校验 | `src/wtforms/form.py` |
| 内置验证器 | `src/wtforms/validators.py` |
| Select 字段的 `pre_validate` | `src/wtforms/fields/choices.py` |
| FieldList / FormField 的校验重写 | `src/wtforms/fields/list.py`、`src/wtforms/fields/form.py` |
| 文档口径 | `docs/fields.rst:46-64`、`docs/validators.rst:11-15, 36-45` |
| 3.3.0 的短路修复说明 | `CHANGES.rst:78-80` |

---

## 1. 一次提交经历的两个阶段

### 1.1 阶段一：`process`（在表单构造时发生）

`Form.__init__` 末尾调用 `self.process(...)`（`src/wtforms/form.py:326`），`BaseForm.process` 依次对每个字段调用 `field.process(formdata, data, extra_filters)`（`src/wtforms/form.py:117-131`）。

`Field.process`（`src/wtforms/fields/core.py:307-351`）做三件事，并**只捕获 `ValueError`**：

```python
self.process_errors = []                      # core.py:322
try:
    self.process_data(data)                   # 322-334
except ValueError as e:
    self.process_errors.append(e.args[0])

if formdata is not None:                      # 336-345
    self.raw_data = formdata.getlist(self.name) if self.name in formdata else []
    try:
        self.process_formdata(self.raw_data)
    except ValueError as e:
        self.process_errors.append(e.args[0])

try:                                          # 347-351
    for filter in itertools.chain(self.filters, extra_filters or []):
        self.data = filter(self.data)
except ValueError as e:
    self.process_errors.append(e.args[0])
```

由此可确定：

1. **转换错误发生在构造期，而不是 `validate()` 期**。`IntegerField` 对 `"abc"`、`DateField` 对 `"2008-bb-cc"` 的失败消息，都是在这一步进入 `process_errors` 的（`numeric.py:89-99`、`datetime.py:61-75`）。
2. 有三个独立的捕获点（Python 数据、表单数据、过滤器），**同一次 process 可以累积多条** `process_errors`。
3. 只捕获 `ValueError`。其他异常（`TypeError`、`IndexError` 等）会直接从 `process()` 抛出，构造表单即失败；`tests/validators/test_validators.py:7-18` 覆盖的是校验器侧的同类行为。
4. `process_errors` 只是"暂存"。**它不会自动出现在 `field.errors` 里**，必须等到 `validate()`。

### 1.2 阶段二：`validate`（显式调用，可多次调用）

`Form.validate`（`src/wtforms/form.py:347-369`）先收集 `validate_<fieldname>` 内联验证器，再交给 `BaseForm.validate`（`src/wtforms/form.py:164-183`）：

```python
success = True
for name, field in self._fields.items():
    ...
    if not field.validate(self, extra):
        success = False
return success
```

两个要点：

- **字段之间不短路**：前一个字段失败，后续字段仍然全部校验；`success` 只是逻辑与的结果。
- `field.validate` 的返回值决定该字段是否"通过"，而它由 `len(self.errors) == 0` 计算（`core.py:265`）。

单个字段的 `Field.validate`（`core.py:226-265`）是整条链的核心：

```python
self.errors = list(self.process_errors)       # 238  ← 转换错误在此"上岗"
stop_validation = False
...
try:
    self.pre_validate(form)                   # 246
except StopValidation as e:                   # 247-250
    if e.args and e.args[0]:
        self.errors.append(e.args[0])
    stop_validation = True
except ValidationError as e:                  # 251-252
    self.errors.append(e.args[0])

if not stop_validation:                       # 255-257
    chain = itertools.chain(self.validators, extra_validators)
    stop_validation = self._run_validation_chain(form, chain)

try:
    self.post_validate(form, stop_validation) # 260-261
except ValidationError as e:
    self.errors.append(e.args[0])

return len(self.errors) == 0                  # 265
```

`_run_validation_chain`（`core.py:267-285`）对每个验证器：

```python
try:
    validator(form, self)
except StopValidation as e:
    if e.args and e.args[0]:
        self.errors.append(e.args[0])
    return True
except ValidationError as e:
    self.errors.append(e.args[0])
```

---

## 2. 转换错误（process_errors）到底如何影响最终错误

### 2.1 只在 `validate()` 开始时进入 `errors`

`core.py:238` 的 `self.errors = list(self.process_errors)` 是唯一入口。因此：

- 不调用 `validate()`，`field.errors` 为空，模板看不到任何转换错误；
- 每次调用 `validate()` 都会**从 `process_errors` 重新播种**，上一次运行中手工追加或清空的结果不会延续；
- `process_errors` 本身永远保留原始消息，可与 `errors` 不一致。

实测（`IntegerField`，提交 `"abc"`）：

```
初始 process_errors = ['Not a valid integer value.']
第一次 validate() → False, errors = ['Not a valid integer value.']
第二次 validate() → False, errors = ['Not a valid integer value.']   # 重新播种，不重复叠加
```

### 2.2 验证器可以把转换错误"清掉"或"跳过"

这是最容易让提交者困惑的地方，有三条机制：

**(a) Optional / DataRequired / InputRequired 会整体清空 `errors`**

- `Optional.__call__`（`validators.py:361-368`）：输入为空时 `field.errors[:] = []` 后抛不带消息的 `StopValidation`。
- `DataRequired.__call__`（`validators.py:400-410`）：**仅当数据为空**（`data` 为假值且字符串 `strip()` 后为空）时清空，再抛带消息的 `StopValidation`。非空数据（包括转换失败的 `"abc"` 非字符串）不会被清空。
- `InputRequired.__call__`（`validators.py:430-440`）：仅当 `raw_data` 为空或首项为空串时清空。它只看 `raw_data`，因此表单数据缺失、但用 `obj=` / `data=` 预填了非空值时，仍会报 required（与 `DataRequired` 看最终 `data` 形成对照）。

因为 `errors` 在 validate 开始时已被播种为 `process_errors`，这些清空操作**会把转换错误一起抹掉**。结果就是 `.errors` 只剩 `"This field is required."`，而 `.process_errors` 里仍然躺着 `"Not a valid integer value."`。若页面只渲染 `form.errors` / `field.errors`，提交者就看不到"你输入的不是整数"这条信息。

**(b) SelectField / SelectMultipleField 的 `pre_validate` 主动短路**

`choices.py:486-488`：

```python
def pre_validate(self, form):
    if self.process_errors:
        return
    ...
```

`SelectMultipleField` 同理（`choices.py:585-587`）。这是 3.3.0 的有意修复（`CHANGES.rst:78-80`）：避免同一次强制转换失败同时报 "invalid value" 与 "invalid choice" 两条。`tests/fields/test_select.py:151-161` 与 `tests/fields/test_selectmultiple.py:112-123` 用"exactly 一个错误"断言了这一点。

**(c) 验证器按顺序继续执行，不会因为已有 `process_errors` 而停止**

`_run_validation_chain` 不检查 `process_errors`。所以"转换失败 + 普通验证器"通常会在 `errors` 里出现两条（见 §6 场景 D 的变体，实测）：

```
NumberRange(min=0) on IntegerField, 提交 "abc"
→ errors = ['Not a valid integer value.', 'Number must be at least 0.']
```

### 2.3 小结表

| 情形 | `errors`（提交者看到） | `process_errors`（诊断用） |
| --- | --- | --- |
| 无验证器、转换失败 | 原样保留转换消息 | 同一条 |
| 转换失败 + 普通验证器 | 转换消息 + 验证器消息（按顺序） | 转换消息 |
| 转换失败 + `DataRequired`/`InputRequired`（输入为空） | 只剩 required 消息 | 转换消息仍在 |
| `IntegerField("abc")` + `Optional` | 转换消息 + 后续验证器消息（因为 `"abc"` 非空，Optional 不停） | 转换消息 |
| `IntegerField("   ")` + `Optional` | `[]`（Optional 按 `raw_data` 去空白后视为空，清空并停止） | 转换消息仍在 |
| Select 转换失败 | 转换消息（`pre_validate` 短路，不再报 invalid choice）；自定义验证器仍会执行，可再追加 | 转换消息 |

---

## 3. StopValidation 的精确语义

### 3.1 定义

`validators.py:59-69`：

```python
class StopValidation(Exception):
    """
    Causes the validation chain to stop.
    ...
    """
    def __init__(self, message="", *args, **kwargs):
        Exception.__init__(self, message, *args, **kwargs)
```

注意它**不是** `ValidationError` 的子类（后者继承 `ValueError`，`validators.py:50-57`），因此捕获分支互不干扰。

### 3.2 只在两个地方被捕获

1. `pre_validate` 的调用处（`core.py:246-250`）；
2. `_run_validation_chain` 循环内（`core.py:278-281`）。

两处规则一致：

- **有非空消息**（`e.args and e.args[0]` 为真）→ 把消息追加到 `errors`；
- **无消息或空字符串**（裸 `StopValidation()` 或 `StopValidation("")`）→ 不追加，什么都不报；
- 无论哪种，都设置 `stop_validation = True`，后续声明验证器、传入的 extra 验证器以及后续内联验证器**都不再执行**；
- `post_validate` 仍会被调用（见 §4），并收到 `validation_stopped=True`。

实测：

```
StopValidation("first", "second") → 只追加 "first"
StopValidation("")               → errors 为空，字段视为通过（validate 返回 True）
```

### 3.3 与"清空 errors"的组合

`Optional` / `DataRequired` / `InputRequired` 都是"先清空、再 StopValidation"：

- `Optional`：清空 + 裸 Stop → 该字段最终 `errors == []`，**字段通过校验**；
- `DataRequired` / `InputRequired`：清空 + 带消息 Stop → 该字段最终只剩 required 消息。

这解释了为什么"预设了转换错误，但字段为空"时最终只剩一条 required（§6 场景 A/B）。

### 3.4 一个容易踩的边界：`post_validate` 里的 StopValidation

`core.py:260-263` 只捕获 `ValidationError`：

```python
try:
    self.post_validate(form, stop_validation)
except ValidationError as e:
    self.errors.append(e.args[0])
```

若 `post_validate` 抛 `StopValidation`，它**不会被捕获**，会穿出 `Field.validate`、穿出 `BaseForm.validate` 的 for 循环，导致**后续字段不再校验**，并从 `form.validate()` 直接抛出。实测：

```
a.post_validate raises StopValidation("post-escape")
→ form.validate() 抛 StopValidation
→ a.errors == []（未追加）
→ b 从未被 validate，b.errors 仍是类属性的 tuple()
```

现有测试没有覆盖这个行为（见 §7）。

---

## 4. 验证器与 post_validate 的先后关系

### 4.1 单字段完整顺序

```
构造期: Field.process
          process_data → process_formdata → filters
          ValueError 全部进入 process_errors

validate(): Field.validate
  1. errors = list(process_errors)                      # core.py:238
  2. check_validators(extra_validators)                 # core.py:242
  3. pre_validate(form)                                 # core.py:246
       └ StopValidation → 记录消息(若有) + 跳过 4
       └ ValidationError → 记录消息，继续 4
  4. for validator in chain(self.validators, extra_validators):   # core.py:255-257
       └ ValidationError → 追加，继续下一个
       └ StopValidation  → 追加消息(若有)，终止本阶段
  5. post_validate(form, stop_validation)               # core.py:260-261
       └ ValidationError → 追加
       └ 其他异常（含 StopValidation）→ 向上穿出
  6. return len(errors) == 0                             # core.py:265
```

### 4.2 `extra_validators` 的拼装顺序

`Form.validate`（`form.py:359-369`）：

```python
extra = extra_validators.copy() if extra_validators is not None else {}
for name in self._fields:
    inline = getattr(self.__class__, f"validate_{name}", None)
    if inline is not None:
        extra.setdefault(name, []).append(inline)
return super().validate(extra)
```

而 `Field.validate` 使用 `itertools.chain(self.validators, extra_validators)`（`core.py:256`）。因此字段上的实际顺序是：

```
声明时 validators  →  调用方 extra_validators  →  validate_<fieldname>（最后）
```

实测（三个验证器都记录被调用）：

```
order: ['declared1', 'declared2', 'caller-extra', 'inline']
```

`post_validate` 永远在上述全部之后，即使链已被 StopValidation 截断也会执行（`stopped` 参数告诉它是否被截断）。

两点补充：

- `extra = extra_validators.copy()` 是浅拷贝；若调用方传入了 `{"a": [v]}` 且表单又有 `validate_a`，`setdefault` 会**就地 append 到调用方那个列表**，属于可观察的副作用（源码行为，无测试断言，已实测确认）。
- 只有 `Form.validate` 会注入内联验证器；`BaseForm.validate` 不会。`tests/test_form.py` 中的 `get_form()` 用的是 `BaseForm`，其验证器来自构造参数。

### 4.3 错误列表的追加顺序

`errors` 的顺序 = 执行顺序：

```
process_errors（播种） → pre_validate 消息 → 各验证器消息（按序） → post_validate 消息
```

`tests/fields/test_field.py:209-224` 用 `["stop with message", "Post-stopped"]` 直接断言了"Stop 消息在前、post 消息在后"。

---

## 5. 提交者看到的逐字段错误是怎么形成的

### 5.1 表单层

1. `Form.validate` 遍历 `self._fields`（按字段创建顺序，`FormMeta` 用 `creation_counter` 排序，`form.py:224-234`），**每个字段都校验**；
2. 单个字段失败只影响该字段，不阻止后续字段；
3. 最终 `Form.errors`（`form.py:189-194`）是**惰性读取**的：

```python
errors = {name: f.errors for name, f in self._fields.items() if f.errors}
if self.form_errors:
    errors[self._form_error_key] = self.form_errors
```

因此：

- 通过字段（`errors == []`）不会出现在 `form.errors` 中；
- 校验后再往某字段 `.errors` 追加，`form.errors` 下一次访问就会看到（`tests/test_form.py:291-304`）；
- 表单级错误挂在与 `_form_error_key`（默认 `""`）对应的键上（`tests/test_form.py:188-208`）。

### 5.2 三类字段的错误形状不同

| 字段类型 | `field.errors` 形状 | 来源 |
| --- | --- | --- |
| 普通字段（String/Integer/Date/Select…） | `list[str]` | `Field.validate` |
| `FormField` | `dict[str, list[str]]`，即内嵌表单的 `form.errors` | `fields/form.py:76-82, 110-112` |
| `FieldList` | `list[list[str] \| dict ...]`，逐项错误 + 自身验证器错误追加在末尾 | `fields/list.py:120-137` |

`FormField.validate` 直接 `return self.form.validate()`，不执行自身的 `pre_validate` / `post_validate` / `validators`；构造时传 `validators` 或调用时传 `extra_validators` 都会 `TypeError`（`fields/form.py:34-38, 77-81`）。`FieldList.validate` 先校验所有子项，再跑自己的验证器：

```python
self.errors = []
for subfield in self.entries:
    subfield.validate(form)
    self.errors.append(subfield.errors)
if not any(x for x in self.errors):
    self.errors = []
chain = itertools.chain(self.validators, extra_validators)
self._run_validation_chain(form, chain)
```

注意 `FieldList` 不走 `pre_validate`/`post_validate`（它重写了整个 `validate`）。

---

## 6. 具体场景：审批表

下面这个表单同时包含必填规则、条件可选规则、字段级条件规则（内联验证器）和内置 `pre_validate`（SelectField）。代码可在仓库根目录用 `PYTHONPATH=src python` 直接运行。

```python
class ApprovalForm(Form):
    title = StringField("Title", validators=[
        DataRequired(), Length(max=20, message="Title too long")])
    amount = IntegerField("Amount", validators=[
        DataRequired(), NumberRange(min=1, max=10000, message="Amount out of range")])
    reason = TextAreaField("Reason", validators=[
        Optional(), Length(max=10, message="Reason too long")])
    approver = SelectField("Approver", choices=[("alice", "Alice"), ("bob", "Bob")],
                           validators=[DataRequired()])

    def validate_amount(self, field):          # 内联验证器，最后执行
        if field.data is not None and field.data > 5000 and not self.reason.data:
            raise ValidationError("Amount over 5000 needs a reason")
```

### 场景 A：全部留空

```
validate() -> False
form.errors = {
  'title':    ['This field is required.'],
  'amount':   ['This field is required.'],
  'approver': ['This field is required.'],
}
逐字段：
  title:    data=None  raw=[]  process_errors=[]  errors=['This field is required.']
  amount:   data=None  raw=[]  process_errors=[]  errors=['This field is required.']
  reason:   data=None  raw=[]  process_errors=[]  errors=[]
  approver: data=None  raw=[]  process_errors=[]  errors=['This field is required.']
```

逐字段形成过程：

- `title` / `amount`：`DataRequired` 先看到空数据，清空 `errors`、抛带消息的 `StopValidation`，`Length` / `NumberRange` / 内联验证器全部不执行 → 一条 required。
- `reason`：`Optional` 看到 `raw_data` 为空，清空 `errors`、抛裸 `StopValidation` → 零错误，字段通过。
- `approver`：这是最有代表性的一条。`SelectField.pre_validate`（`choices.py:486-499`）在没有选中项时会 `raise ValidationError("Not a valid choice.")`，它被 `core.py:251-252` 记录但**不停止链**；随后 `DataRequired` 发现 `data is None`，执行 `field.errors[:] = []`，把 `"Not a valid choice."` **清掉**，再抛 `StopValidation("This field is required.")`，追加 required。所以提交者只看到 required，而不是 choice 错误。`tests/fields/test_select.py:379-391`、`tests/fields/test_selectmultiple.py:198-210`、`tests/fields/test_radio.py:108-115` 断言的正是这个最终形态。

### 场景 B：标题只填空格、金额非数字、审批人非法

提交：`title='   '`、`amount='abc'`、`approver='mallory'`

```
validate() -> False
form.errors = {
  'title':    ['This field is required.'],
  'amount':   ['This field is required.'],
  'approver': ['Not a valid choice.'],
}
  title:    data='   ' raw=['   '] process_errors=[]                    errors=['This field is required.']
  amount:   data=None  raw=['abc'] process_errors=['Not a valid integer value.'] errors=['This field is required.']
  approver: data='mallory' raw=['mallory'] process_errors=[]           errors=['Not a valid choice.']
  reason:   data=None  raw=[]  process_errors=[]                       errors=[]
```

逐字段形成过程：

- **title**：`DataRequired` 的判据是 `data and (非字符串 or data.strip())`（`validators.py:401`）。`'   '` 是真值但 `strip()` 后为空 → 失败；`errors[:] = []` 后再抛 required。于是 `Length(max=20)` 根本没跑，即使 `'   '` 实际长度合格、或超长，错误集合都只会是 required。
- **amount**：构造期 `int('abc')` 抛 `ValueError` → `process_errors = ['Not a valid integer value.']`，`data = None`（`numeric.py:89-99`）。`validate` 把这条种子放进 `errors`；`DataRequired` 看到 `None` → 清空 `errors`（转换消息被抹掉）→ 抛 required；`NumberRange` 与内联 `validate_amount` 均不执行。**提交者看到"必填"，但"不是整数"的诊断只剩在 `field.process_errors` 里**；如果页面只渲染 `form.errors`，这条信息就丢了。
- **approver**：`SelectField.process_formdata` 对 `'mallory'` 做 `coerce`（默认 `str`）成功，`process_errors` 为空，因此 `pre_validate` 不会短路；由于没有任何选中项，它抛 `ValidationError("Not a valid choice.")`。该错误被记录但 `stop_validation` 仍为 `False`，于是链继续执行 `DataRequired`——`data='mallory'` 非空，通过。最终恰好一条 choice 错误。**这正是 `pre_validate` 的 `ValidationError` 与 `StopValidation` 的区别**：前者只记录、不截断。
- **reason**：`Optional` 看到 `raw_data=[]`（键缺失）→ 清空并裸停止 → 无错误。

### 场景 C：金额超限且没有理由

提交：`title='ok'`、`amount='7000'`、`reason=''`、`approver='alice'`

```
validate() -> False
form.errors = {'amount': ['Amount over 5000 needs a reason']}
  title:    data='ok'       errors=[]
  amount:   data=7000       process_errors=[]  errors=['Amount over 5000 needs a reason']
  reason:   data=''         process_errors=[]  errors=[]
  approver: data='alice'    errors=[]
```

- `amount`：`process` 成功；`errors` 从空开始；`DataRequired` 通过；`NumberRange(1, 10000)` 通过（7000 在范围内）；**内联 `validate_amount` 最后执行**，读 `self.reason.data`（已处理完的 `''`），抛 `ValidationError` → 追加。
- `reason`：`Optional` 先于 `Length` 执行，看到空串（`raw_data=['']` 去空白）→ 清空并停止 → 0 错误。
- 其余字段通过，因此 `form.errors` 只含 `amount`。

### 场景 D：理由超长、金额正常

提交：`reason='this reason is too long'`、`amount='100'`

```
validate() -> False
form.errors = {'reason': ['Reason too long']}
  reason: data='this reason is too long'  process_errors=[]  errors=['Reason too long']
  amount: data=100  errors=[]
```

- `reason`：`Optional` 因输入非空而放行；`Length(max=10)` 失败 → 追加 `"Reason too long"`；`validate_amount` 的 `data > 5000` 分支不成立 → 无额外错误。
- 这说明 `Optional` 只拦"空输入"，**不会拦非法输入**：把 `reason` 换成 `IntegerField(validators=[Optional(), NumberRange(min=1)])` 并提交 `'abc'`，会得到 `errors = ['Not a valid integer value.', 'Number must be at least 1.']`。

### 场景 E：Optional 清空坏输入

提交：`reason='   '`

```
validate() -> True, form.errors = {}
  reason: data='   ' raw=['   '] process_errors=[] errors=[]
```

`reason` 是 `TextAreaField`，空白的 `raw_data` 被 Optional 的 `strip` 判据视为空 → 清空并停止。注意判据看的是 **`raw_data`**（`validators.py:361-368`），不是 `data`。

### 场景 F（用于说明顺序）：内联验证器读其他字段

场景 C 中 `validate_amount` 能读到 `self.reason.data = ''`，是因为：
1. `Form.process` 在构造期已经处理完所有字段；
2. `Form.validate` 的 for 循环按字段创建顺序，`amount` 在 `reason` 之后声明，所以校验 `amount` 时 `reason` 的 `data` 早已就绪。
即使调整声明顺序（`reason` 放在 `amount` 前），读取也仍然安全，因为**校验阶段不会重新处理数据**；`data` 在校验开始前已全部就位。跨字段校验依赖的是"处理已完成"，而不是"校验顺序"。

---

## 7. 哪些结论有测试直接支持

图例：✅ = 现有测试直接断言；⚠️ = 源码可证、本次实验验证但没有测试断言；📄 = 只有文档/变更记录表述。

| # | 结论 | 代码依据 | 测试支持 |
| --- | --- | --- | --- |
| 1 | `pre_validate` 在声明验证器之前运行 | `core.py:244-257` | ✅ `tests/fields/test_field.py:209-217`：`PrePostTestField` 声明了 `Length(max=1)`，数据 `"stopmessage"` 超长却只报 `"stop with message"`，证明 `Length` 未执行 |
| 2 | `pre_validate` 抛 `StopValidation`：带消息 → 唯一错误；裸抛 → 无错误 | `core.py:246-250` | ✅ 同上：`"stoponly"` → `[]`，`"stopmessage"` → `["stop with message"]` |
| 3 | `pre_validate` 抛 `ValidationError` 不阻断后续验证器 | `core.py:251-252` | ⚠️ 无直接测试；实测 `errors == ['pre', 'too long']` |
| 4 | 链上多个 `ValidationError` 累积；`StopValidation` 截断链 | `core.py:275-285` | ✅ 截断的间接证据同 #1；累积表现为 `tests/fields/test_field.py:220-224` 的两元素列表，但该处是"pre + post"而非"两个普通验证器"，所以"两个普通验证器累积"只能算 ⚠️ |
| 5 | `post_validate` 在所有验证器之后运行，且被停止时仍运行；其错误追加在末尾 | `core.py:259-263` | ✅ `tests/fields/test_field.py:220-224`：`"stop-post"` 在 `pre_validate` 被 `StopValidation` 截断，`post_validate` 仍被调用并追加 `"Post-stopped"`，最终 `["stop with message", "Post-stopped"]` |
| 6 | `post_validate` 抛 `StopValidation` 不被捕获，会中断整个表单校验 | `core.py:260-263` | ⚠️ 无测试；实测异常穿出 `form.validate()` |
| 7 | `Optional` 清空 `errors` 并抛 `StopValidation` | `validators.py:361-368` | ✅ 单元级：`tests/validators/test_optional.py:18-39`（预先塞错误，调用后变 0）。集成后的截断行为 = ⚠️ |
| 8 | `DataRequired` / `InputRequired` 清空 `errors` 并抛带消息的 `StopValidation` | `validators.py:400-410, 430-440` | ✅ `tests/validators/test_data_required.py:28-39`（DataRequired 清空）；InputRequired 清空无单测，但其"覆盖 `pre_validate` 错误"由 #11 间接支持 |
| 9 | 转换错误先进 `process_errors`，`validate` 时复制到 `errors` | `core.py:322-351, 238` | ✅ `tests/fields/test_integer.py:20-27`、`tests/fields/test_date.py:25-32`、`tests/fields/test_float.py:22-29`、`tests/fields/test_filters.py:18-23`（同时断言 `process_errors` 与 `errors` 长度） |
| 10 | 无验证器时转换错误原样出现在 `errors` | 同上 | ✅ `tests/fields/test_integer.py:50-60`、`tests/fields/test_date.py:44-53`、`tests/fields/test_select.py:980-987` |
| 11 | 字段为空时，`pre_validate` 的 choice 错误会被 `DataRequired`/`InputRequired` 清掉，最终只剩 required | `choices.py:486-499`；`validators.py:400-410/430-440` | ✅ `tests/fields/test_select.py:379-391`、`tests/fields/test_selectmultiple.py:198-210`、`tests/fields/test_radio.py:108-115`（空 Select 的 `errors` 恰为 `["This field is required."]`）。同样的"DataRequired 可清空转换错误"组合 = ⚠️ |
| 12 | Select 的转换失败时 `pre_validate` 短路，只报 invalid value | `choices.py:486-488, 585-587` | ✅ `tests/fields/test_select.py:151-161`、`tests/fields/test_selectmultiple.py:112-123, 345-355`（断言恰好一条消息）；`CHANGES.rst:78-80` 说明意图 |
| 13 | `Form.validate` 遍历所有字段，不因前一字段失败而短路 | `form.py:175-183` | ✅ `tests/fields/test_date.py:25-32`：同一表单中 `a` 与 `b` 在单次 `validate()` 后各自都有错误 |
| 14 | 通过字段不出现在 `form.errors`；`errors` 惰性读取 | `form.py:189-194` | ✅ `tests/test_form.py:28-37`（通过时 `{}`）；`tests/test_form.py:291-304`（校验后 append 立即可见） |
| 15 | `FieldList` 的错误是逐项列表，自身验证器错误追加在后 | `fields/list.py:120-137` | ✅ `tests/fields/test_list.py:371-395`、`437-441` |
| 16 | `FormField` 不接受 `validators` / extra，校验委托内嵌表单，错误是内嵌 dict | `fields/form.py:34-38, 76-82, 110-112` | ✅ `tests/fields/test_form.py:90-111`（三种 `TypeError`） |
| 17 | 内联 `validate_<name>` 在声明验证器与调用方 extra 之后执行 | `form.py:359-369`；`core.py:256` | ⚠️ 无顺序断言；`tests/test_form.py:170-185` 只断言最终布尔值 |
| 18 | `Field.validate` 每次从 `process_errors` 重新播种，重复校验不叠加 | `core.py:238` | ⚠️ 无重复校验断言；实测两次结果一致 |
| 19 | 非 `ValidationError`/`StopValidation` 的异常从校验链直接上抛 | `core.py:275-285` 无 `except Exception` | ✅ `tests/validators/test_validators.py:7-18`（`IndexError` / `ZeroDivisionError` / `ValueError`） |
| 20 | 空消息的 `StopValidation` 等于"静默停止" | `core.py:248, 279` | ✅ 裸 `StopValidation()` 的 `message` 默认就是 `""`，`tests/fields/test_field.py:209-217` 的 `"stoponly"` → `[]` 覆盖了该路径；显式传 `""` 等价，无独立测试 |
| 21 | `Optional` 以 `raw_data` 判空；无 formdata 时 `raw_data is None`，Optional 必然停止 | `validators.py:361-368`；`core.py:336-340` | ⚠️ 单元测试 `tests/validators/test_optional.py:7-39` 手动设置 `raw_data`；"程序化传入数据也会被跳过"无集成测试 |
| 22 | 表单级错误挂在 `errors[""]` | `form.py:36, 189-194` | ✅ `tests/test_form.py:188-208` |

### 现有测试的覆盖缺口（可直接补测的点）

1. **链内多验证器累积**：没有测试对一个字段声明两个都会失败的验证器并断言错误列表长度/顺序。
2. **`pre_validate` 的 `ValidationError` 不截断链**：现有 `test_pre_stop` 只测了 `StopValidation`。
3. **`post_validate` 抛 `StopValidation`**：完全无覆盖，且这是会中断整张表单的行为。
4. **转换错误 + `DataRequired` 的清除组合**：`test_data_required_clobber` 只直接调用验证器；没有"IntegerField 提交非整数 → 最终 `errors` 只剩 required"的集成断言。
5. **`Optional` 与程序化数据**：没有测试提交表单数据缺失、但通过 `data=` / `obj=` 预填时 Optional 的行为；源码会因 `raw_data is None` 而直接跳过。
6. **`extra_validators` 与内联验证器的相对顺序**：无断言。
7. **重复调用 `validate()`**：无测试验证"每次从 `process_errors` 重新播种"而不是叠加。
8. **`StopValidation("")`**：无测试。
9. **`FieldList` 不调用 `pre_validate`/`post_validate`**：无测试（本次实测确认：自定义 `FieldList.pre_validate` 抛错也不会生效）。
10. **`tests/validators/test_email.py` 在缺少可选依赖时无法收集**，属于环境相关的收集失败，不是产品缺陷。

---

## 8. 一页速查

| 问题 | 答案 |
| --- | --- |
| 转换错误何时产生？ | 构造期 `Field.process`，只捕获 `ValueError`，存 `process_errors` |
| 转换错误何时进入 `errors`？ | `validate()` 第一行 `errors = list(process_errors)` |
| 转换错误会消失吗？ | 会：`errors[:] = []`（Optional/DataRequired/InputRequired）或 Select 的 `pre_validate` 短路；`process_errors` 保留 |
| `StopValidation` 在哪被捕获？ | `pre_validate` 与验证器链；**`post_validate` 中不捕获** |
| 带消息与不带消息？ | 非空消息追加；裸抛/空串静默，但都停止后续验证器 |
| `pre_validate` 的 `ValidationError`？ | 只记录，不停止链 |
| 顺序？ | `pre_validate` → `validators` → 调用方 extra → `validate_<name>` → `post_validate` |
| 某字段失败会阻止其他字段？ | 不会（表单遍历所有字段）；但 `post_validate` 抛 `StopValidation` 例外 |
| 最终错误形状？ | 普通字段 `list[str]`；`FormField` 嵌套 `dict`；`FieldList` 逐项列表；表单级 `errors[""]` |
