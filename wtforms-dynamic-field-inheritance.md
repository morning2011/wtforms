# WTForms 动态字段收集、绑定与继承可见性分析报告

**场景**：管理后台按角色（admin / editor / viewer …）派生表单，字段声明在 `Form` 子类的类属性上；问题集中在**首次实例化之后的动态增删**、**多重继承/MRO 顺序**，以及“字段明明定义了却消失 / 删掉后又复现 / 顺序与预期不符”的边界判定。

**分析对象**：本仓库 WTForms（`src/wtforms/__init__.py:45` 标注 `__version__ = "3.3.2"`，工作区含未发布的 3.3.3 变更；HEAD `0b12826`）。

**分析方法**：

1. 通读字段收集（元类）、绑定（`BaseForm`/`UnboundField`）、实例化后访问/删除的全部相关源码；
2. 编写自包含探针脚本 `/tmp/wtforms-verify/verify_boundaries.py`（全文见[附录 A](#附录-a验证脚本全文)），在 `python3.12` + 仓库 `src/` 下实测，**48 条断言全部通过**（完整转录见[附录 B](#附录-b实测完整转录)）；
3. 运行仓库自带测试做基线核对：`tests/test_form.py` **24 passed**，全量 `pytest` **563 passed**。

**一句话结论**：WTForms 的声明式字段在**类创建时只是 `UnboundField` 描述性对象**；真正的“字段清单”在**该类第一次被实例化时**由元类扫描 `dir(cls)` 生成并缓存为 `cls._unbound_fields`；实例化时这份清单被逐个绑定成 `_fields` 里的具体 `Field`，并在 `Form.__init__` 末尾**复制为实例属性遮蔽类属性**。因此“类级 schema”与“实例级字段状态”是两层独立对象：类级增删靠元类钩子清缓存、只影响**之后新建的实例**（且缓存失效**不沿继承链传播**）；实例级 `del form.x` 只裁剪**当前实例**并把属性掩码为 `None`；而 `Form` 刻意禁止实例级 `form[name] = ...` 加字段，绕过 `_fields` 裸改会造成映射视图与属性视图分裂。字段顺序由全局 `creation_counter` 排序决定，**不是 MRO 顺序、也不是类体声明的拼接顺序**。

---

## 目录

1. [问题模型与三层对象](#1-问题模型与三层对象)
2. [字段收集：元类如何在首次实例化时建清单](#2-字段收集元类如何在首次实例化时建清单)
3. [字段绑定：从 `UnboundField` 到实例上的 `Field`](#3-字段绑定从-unboundfield-到实例上的-field)
4. [实例化后的可见性模型](#4-实例化后的可见性模型)
5. [字段消失与复现的可核验边界](#5-字段消失与复现的可核验边界)
6. [责任边界：类级覆盖 vs 实例级修改](#6-责任边界类级覆盖-vs-实例级修改)
7. [管理后台角色派生的推荐形态与反模式](#7-管理后台角色派生的推荐形态与反模式)
8. [自行复验与证据索引](#8-自行复验与证据索引)
9. [附录 A：验证脚本全文](#附录-a验证脚本全文)
10. [附录 B：实测完整转录](#附录-b实测完整转录)

---

## 1. 问题模型与三层对象

理解所有“消失/复现/顺序”问题，关键是区分三个生命周期不同的层：

| 层 | 对象 | 何时产生 | 存放位置 | 谁能改 |
|---|---|---|---|---|
| **L0 字段声明** | `UnboundField` 实例（带 `creation_counter`） | 类体执行 `name = StringField()` 时（[`core.py:28-32`](src/wtforms/fields/core.py#L28-L32) 的 `Field.__new__` 双态构造） | 类 `__dict__`，沿 MRO 可解析 | 类定义、类赋值/删除（元类拦截） |
| **L1 类字段清单** | `[(python_name, UnboundField), ...]` | **该类第一次实例化时**由 `FormMeta.__call__` 扫描生成，缓存于 `cls._unbound_fields` | 类属性（一个普通 `list`） | 元类在类属性增删时置 `None` 使其下次重建；也可被直接改写（内部行为） |
| **L2 实例绑定字段** | 具体 `Field` 实例（有 `.data/.errors/...`） | 每次 `Form(...)` 构造，按 L1 逐个 `bind()` | `form._fields`（`OrderedDict`）**以及** `form.__dict__[name]`（`Form.__init__` 末尾 `setattr`） | 视图/控制器：`process/validate`、删字段、改字段状态；`Form` 禁止映射式加字段 |

数据流方向是单向的：

```
类体:  name = StringField()
          │  Field.__new__ 检测无 _form → 返回 UnboundField
          ▼
类 __dict__[name] : UnboundField(creation_counter=N)   ── L0
          │
首次 FormClass()  → FormMeta.__call__
          │  dir(cls) 扫描 + _formfield 标记过滤
          │  sort(key=(creation_counter, name))
          ▼
Class._unbound_fields = [(name, UB), ...]              ── L1（缓存）
          │
Form.__init__ → BaseForm.__init__
          │  meta.bind_field → UB.bind(form, name, ...)
          ▼
form._fields = OrderedDict([(name, BoundField), ...])  ── L2a
          │  Form.__init__ 末尾: setattr(self, name, field)
          ▼
form.__dict__[name] = BoundField                      ── L2b（遮蔽 L0）
          │  self.process(...)
          ▼
field.data / field.errors / 渲染 / validate
```

> 关键事实：`Form` 与 `BaseForm` **都没有定义 `__getattr__`**（全仓 grep 仅 [`core.py:444`](src/wtforms/fields/core.py#L444) 的 `Flags.__getattr__`）。所以 `form.name` 走的是标准属性查找：**实例 `__dict__` → 类 MRO**。实例构造时写入的绑定字段会永久遮蔽同名的类级 `UnboundField`，直到被 `del form.name` 改成 `None` 掩码。

---

## 2. 字段收集：元类如何在首次实例化时建清单

### 2.1 `StringField()` 在类体里得到的是 `UnboundField`

WTForms 字段类继承自 [`Field`](src/wtforms/fields/core.py#L14)。`Field.__new__` 做了双态分派（[`src/wtforms/fields/core.py:28-32`](src/wtforms/fields/core.py#L28-L32)）：

```python
def __new__(cls, *args, **kwargs):
    if "_form" in kwargs:
        return super().__new__(cls)      # 绑定时：真正的 Field 实例
    else:
        return UnboundField(cls, *args, **kwargs)  # 类体声明时：未绑定描述对象
```

`UnboundField` 自身带 `_formfield = True` 和一个**进程级全局递增**的 `creation_counter`（[`core.py:403-413`](src/wtforms/fields/core.py#L403-L413)）：

```python
class UnboundField:
    _formfield = True
    creation_counter = 0
    def __init__(self, field_class, *args, name=None, **kwargs):
        UnboundField.creation_counter += 1
        ...
        self.creation_counter = UnboundField.creation_counter
```

因此类体中的 `username = StringField()` 并不产生可用字段，只产生一个“配方”。`UnboundField` **没有 `__get__` 描述符协议**，所以类属性访问 `RoleForm.username` 直接返回该 `UnboundField` 对象（实测转录第 10 行：`type(RoleForm.username) = UnboundField`）。

### 2.2 收集发生在 `FormMeta.__call__`，且是惰性的

元类 [`FormMeta`](src/wtforms/form.py#L197-L263) 的文档字符串明确写道（[`form.py:201-209`](src/wtforms/form.py#L201-L209)）：

> `_unbound_fields` list … is created at the first instantiation of the form. If any fields are added/removed from the form, the list is cleared to be re-generated on the next instantiation.

核心收集逻辑在 [`FormMeta.__call__`](src/wtforms/form.py#L216-L244)：

```python
def __call__(cls, *args, **kwargs):
    if cls._unbound_fields is None:                 # 仅缓存失效后才重扫
        fields = []
        for name in dir(cls):                       # dir 含全部继承属性，按名字字母序
            if not name.startswith("_"):            # 下划线名字一律不收集
                unbound_field = getattr(cls, name)  # 沿 MRO 解析 → 覆盖后的赢家
                if hasattr(unbound_field, "_formfield"):
                    fields.append((name, unbound_field))
        fields.sort(key=lambda x: (x[1].creation_counter, x[0]))  # 稳定排序
        cls._unbound_fields = fields

    if cls._wtforms_meta is None:                   # 动态组装 Meta 继承链
        bases = []
        for mro_class in cls.__mro__:
            if "Meta" in mro_class.__dict__:        # 只认“本类直接定义”的 Meta
                bases.append(mro_class.Meta)
        cls._wtforms_meta = type("Meta", tuple(bases), {})

    return type.__call__(cls, *args, **kwargs)
```

由此得到收集阶段的四条可核验规则：

1. **触发点是“调用类”（实例化），不是类定义**。类创建时 [`FormMeta.__init__`](src/wtforms/form.py#L211-L214) 只把 `cls._unbound_fields = None`；探针 Probe 1 实测 `RoleForm._unbound_fields` 在首次 `RoleForm()` 前为 `None`。
2. **名字空间来自 `dir(cls)` + `getattr(cls, name)`**：天然合并所有父类；同名属性按 MRO 取到**最派生类的覆盖对象**，重名在清单中只占一个槽位。
3. **筛选标记是 `_formfield`**：`UnboundField` 与 `Field` 类都带该属性（[`core.py:24`](src/wtforms/fields/core.py#L24)、[`core.py:404`](src/wtforms/fields/core.py#L404)）；普通方法、`Meta`、常量、`validate_*` 方法都不会被收集（`validate_*` 是在 [`Form.validate`](src/wtforms/form.py#L364-L367) 时按名反射挂载的）。
4. **顺序是 `(creation_counter, name)` 升序稳定排序**：恢复“字段对象被创建的先后”，同计数器时按名字。注意计数器是 `UnboundField` 类上的**进程全局**计数器——它记录的是所有模块中所有字段配方的构造时刻，而不是某个表单内的定义序号。

### 2.3 缓存失效钩子只认“元类层面的类属性增删”

[`FormMeta`](src/wtforms/form.py#L246-L263) 拦截对**类对象**的赋值与删除：

```python
def __setattr__(cls, name, value):
    if name == "Meta":
        cls._wtforms_meta = None
    elif not name.startswith("_") and hasattr(value, "_formfield"):
        cls._unbound_fields = None      # 字段类属性变化 → 清单作废
    type.__setattr__(cls, name, value)

def __delattr__(cls, name):
    if not name.startswith("_"):
        cls._unbound_fields = None      # 任何非下划线类属性删除都作废
    type.__delattr__(cls, name)
```

边界细节（均有测试/实测支撑）：

- `Cls.new_field = StringField()`：右侧是 `UnboundField`（有 `_formfield`）→ 缓存置 `None`，**下一次 `Cls()` 重扫**（Probe 2，转录第 20 行）。
- `del Cls.some_field`：无论删的是不是字段，只要名字非下划线就清缓存（仓库测试 [`tests/test_form.py:108-112`](tests/test_form.py#L108-L112)）。
- `Cls._m = StringField()`：名字以下划线开头，**不清缓存、也不会被扫描收集**（[`tests/test_form.py:113-114`](tests/test_form.py#L113-L114) 专门锁定此行为）。
- 对缓存本身的直接赋值 `Cls._unbound_fields = [...]` 走 `name.startswith("_")` 分支，**不会**触发自我失效；框架在 `__call__` 内写回清单时同理。
- **失效发生在被操作的那个类上，不向子类传播**。这是第 5.5 节最隐蔽边界的根源：`del Base.email` 只把 `Base._unbound_fields` 置 `None`；已经被实例化过、缓存了清单的 `Admin(Base)` 其 `Admin._unbound_fields` 原封不动。

### 2.4 绑定配置 `Meta` 也按 MRO 动态组装

实例化时 `Form.__init__` 使用 `self._wtforms_meta()`（[`form.py:313`](src/wtforms/form.py#L313)）。该动态 Meta 子类的基类列表按 `cls.__mro__` 顺序收集“在该类自己 `__dict__` 里定义了 `Meta`”的祖先（[`form.py:237-242`](src/wtforms/form.py#L237-L242)），因此 Meta 配置的继承顺序与表单类 MRO 一致；构造时还可用 `meta={...}` 字典做实例级覆盖（[`form.py:314-315`](src/wtforms/form.py#L314-L315) + [`meta.py:127-132`](src/wtforms/meta.py#L127-L132)）。Probe 4 实测普通继承链下动态 Meta 的 MRO 为 `['Meta', 'DefaultMeta', 'object']`（转录第 71 行）。

> 管理后台常开启 CSRF：`DefaultMeta.csrf = False`（[`meta.py:68`](src/wtforms/meta.py#L68)），开启后 [`BaseForm.__init__`](src/wtforms/form.py#L45-L47) 会把 CSRF 字段以 `(name, UnboundField)` 元组 **chain 在声明字段之后**追加绑定（`setup_form` 契约见 [`wtforms/csrf/core.py:50-62`](src/wtforms/csrf/core.py#L50-L62)）。CSRF 字段与声明字段在 L2 层适用完全相同的可见性/删除规则。

---

## 3. 字段绑定：从 `UnboundField` 到实例上的 `Field`

### 3.1 `Form.__init__` → `BaseForm.__init__` 的绑定循环

[`Form.__init__`](src/wtforms/form.py#L277-L326) 先构造 Meta 实例，然后把类清单 `self._unbound_fields` 交给 [`BaseForm.__init__`](src/wtforms/form.py#L20-L55)：

```python
self._fields = OrderedDict()                         # form.py:38
...
for name, unbound_field in itertools.chain(fields, extra_fields):
    field_name = unbound_field.name or name          # form.py:50
    options = dict(name=field_name, prefix=prefix, translations=translations)
    field = meta.bind_field(self, unbound_field, options)   # form.py:52
    self._fields[name] = field                       # form.py:53 ← 键是 Python 属性名
```

默认 `meta.bind_field` 就是 `UnboundField.bind`（[`meta.py:14-28`](src/wtforms/meta.py#L14-L28)、[`core.py:418-427`](src/wtforms/fields/core.py#L418-L427)）：

```python
def bind(self, form, name, prefix="", translations=None, **kwargs):
    kw = dict(self.kwargs, name=name, _form=form,
              _prefix=prefix, _translations=translations, **kwargs)
    return self.field_class(*self.args, **kw)        # 带 _form → Field.__new__ 返回真实例
```

注意两个名字的区分：

- **`_fields` 的键 `name`** 来自类清单元组的第一项，即 Python 属性名，也是 `form.name`、`validate_<name>` 反射、`form.data` 字典的键；
- **传给字段的 `name=field_name`** 是 HTML/提交数据匹配名：默认等于 Python 名；若字段构造时显式传了 `name=`（被 `UnboundField.name` 收下，[`core.py:411`](src/wtforms/fields/core.py#L411)）或表单有 `prefix`（[`form.py:31-32`](src/wtforms/form.py#L31-L32)、[`core.py:121`](src/wtforms/fields/core.py#L121) `self.name = _prefix + name`），两者会不同。

### 3.2 `Form` 独有的“实例属性遮蔽”步骤

`BaseForm` 只把字段放进 `_fields`，**不**写实例属性（所以 `BaseForm` 必须用 `form["test"]` 访问，删除后 `form.test` 直接 `AttributeError`，见 [`tests/test_form.py:46-51`](tests/test_form.py#L46-L51)）。而声明式 `Form` 在绑定完成后多做一步（[`form.py:322-325`](src/wtforms/form.py#L322-L325)）：

```python
for name, field in self._fields.items():
    # Set all the fields to attributes so that they obscure the class
    # attributes with the same names.
    setattr(self, name, field)
self.process(formdata, obj, data=data, **kwargs)    # form.py:326
```

这一步是 `form.username` 能直接拿到**绑定字段**的原因，也是实例级 `del form.username` 产生 `None` 掩码的前提。构造末尾立即调用 `process`，所以声明式表单在 `Form(...)` 返回时字段已经完成默认值/提交数据处理；而 `BaseForm` 不会自动 `process`，文档明确要求手动调用（[`docs/forms.rst:291-295`](docs/forms.rst#L291-L295)）。

### 3.3 绑定后的协议面

`BaseForm` 以 `_fields` 为唯一事实源实现全部容器协议（[`form.py:57-75`](src/wtforms/form.py#L57-L75)）：

- 迭代 `iter(form)` → 按 `OrderedDict` 插入顺序产出绑定字段；
- `name in form` → `name in self._fields`；
- `form[name]` → `self._fields[name]`；
- `BaseForm` 的 `form[name] = unbound` 会**立即绑定**（[`form.py:69-71`](src/wtforms/form.py#L69-L71)）；
- `form.data` / `form.errors` / `form.validate()` / `form.process()` 全部遍历 `self._fields`（[`form.py:117-131`](src/wtforms/form.py#L117-L131)、[`164-194`](src/wtforms/form.py#L164-L194)）；
- 渲染 `str(field)` / `field()` 最终走 `meta.render_field` → widget（[`core.py:152-179`](src/wtforms/fields/core.py#L152-L179)、[`meta.py:51-64`](src/wtforms/meta.py#L51-L64)），渲染哪些字段同样由 `_fields` 迭代决定。

---

## 4. 实例化后的可见性模型

实例化完成后，同一个字段名在两个命名空间各有一个对象，正常情况下它们指向同一个绑定字段的“两个入口”，但删除/裸改会让它们分叉：

| 访问通道 | 正常构造后 | `del form.x` 之后 | 类级事后新增 `Cls.y`，旧实例 `f` | 直接写 `f._fields['z']=bound` |
|---|---|---|---|---|
| `'x' in f` / `f['x']` / `iter(f)` / `f.data` / `f.validate()` / 渲染 | 绑定 `Field` | **消失**（`_fields` 已删） | 不含 `y` | **可见**（映射/迭代/校验/数据） |
| `f.x` 属性访问 | 实例 `__dict__['x']` = 绑定 `Field` | 实例 `__dict__['x']` = **`None`**（[`form.py:333`](src/wtforms/form.py#L333)） | 实例无 `y` → 落到**类 `__dict__` 的 `UnboundField`**（不可用，无 `.data`） | 实例无 `z` 且类无 `z` → **`AttributeError`**；若与已有名同名则看到**旧实例属性** |
| `type(f.x)` | 具体字段类（如 `StringField`） | `NoneType` | `UnboundField` | 见左；`f['z']` 是新字段而 `f.z` 可能是旧对象/`None` |
| 同类新实例 `Cls()` | — | 字段按类清单重新绑定，**复现** | 缓存已失效则**包含 `y`** | 与 `f` 无关 |

`Form` 对实例映射写做了显式封禁（[`form.py:328-329`](src/wtforms/form.py#L328-L329)）：

```python
def __setitem__(self, name, value):
    raise TypeError("Fields may not be added to Form instances, only classes.")
```

而实例删除有两套入口、最终汇合（[`form.py:331-345`](src/wtforms/form.py#L331-L345)）：

```python
def __delitem__(self, name):
    del self._fields[name]
    setattr(self, name, None)          # 用 None 盖住类级 UnboundField

def __delattr__(self, name):
    if name in self._fields:
        self.__delitem__(name)         # del form.x 与 del form["x"] 同路径
    else:
        # 幂等：名字是类级字段但实例已删过 → 再次掩码为 None
        unbound_field = getattr(self.__class__, name, None)
        if unbound_field is not None and hasattr(unbound_field, "_formfield"):
            setattr(self, name, None)
        else:
            super().__delattr__(name)  # 普通属性 → 真删，再删抛 AttributeError
```

这解释了仓库测试锁定的三组行为：`test_field_removal`（[`tests/test_form.py:217-225`](tests/test_form.py#L217-L225)）、`test_delattr_idempotency`（[`tests/test_form.py:228-241`](tests/test_form.py#L228-L241)）、`test_field_adding_disabled`（[`tests/test_form.py:211-214`](tests/test_form.py#L211-L214)）。

---

## 5. 字段消失与复现的可核验边界

下面每条边界都给出：**触发操作 → 框架机制 → 可观测判据 → 实测/测试证据**。探针编号对应[附录 A](#附录-a验证脚本全文)脚本中的 Probe 1–8，输出摘录自[附录 B](#附录-b实测完整转录)。

### 5.1 边界总表

| # | 情形 | 作用层 | 字段在“当前实例” | 字段在“之后的新实例” | 最可靠判据 |
|---|---|---|---|---|---|
| B1 | 首次实例化前查看 `Cls._unbound_fields` | L1 | — | `None`，实例化时才收集 | `Cls._unbound_fields is None` |
| B2 | 首次实例化后 **类级新增**字段 | L0→L1 | **不变（冻结）**；属性访问会穿透到类级 `UnboundField` | 元类清缓存 → 重扫后**出现** | 对比 `list(f._fields)` 与 `Cls()._fields` |
| B3 | `del Sub.field`（删除子类覆盖） | L0/L1 | 已建实例不变 | 重扫时 MRO 露出**基类同名字段**（“复现”但是另一个对象/类型） | `dict(Cls._unbound_fields)['field'] is Base.field` |
| B4 | 再 `del Base.field`（删基类定义） | L0/L1 | 已建实例不变 | 基类新实例**消失**；但**已缓存的子类新实例仍绑定**该字段（陈旧清单引用） | 删后立即记录 `Base._unbound_fields is None` 而 `Sub._unbound_fields is not None` |
| B5 | 多重继承同名 | L0/L1 | — | MRO 最派生赢家占位，其余同名**不收集** | `entry is Left.shared` |
| B6 | 继承/覆盖后字段顺序“错乱” | L1 排序 | 实例顺序 = `_fields` 顺序 | 按 `(creation_counter, name)`，覆盖字段因新计数器**后移** | `[n for n,_ in Cls._unbound_fields]` |
| B7 | `del form.x` / `del form["x"]` | L2 | 从迭代/数据/校验/渲染消失，`form.x is None` | 类未动 → 新实例**复现** | `"x" not in form and form.x is None` |
| B8 | `form["x"] = ...` 加字段 | L2 | **直接 `TypeError`**（`Form` 封禁） | — | `pytest.raises(TypeError)` |
| B9 | 裸写 `form._fields['z']=bound` | L2a | 映射层可见、属性层不可见/身份分裂；未 `process` 无 `.data` | 无关 | `form['z']` 与 `form.z` 不一致 |
| B10 | `BaseForm({...})` / `base["z"]=...` / `del base["z"]` | L2 容器 | 官方动态路径，立即绑定、`process` 后有数据 | 每次构造独立 | `base.data` |
| B11 | 角色工厂为每角色建独立类 | L0/L1 | 类级变更只影响该角色类的未来实例 | 角色间隔离 | 两个角色类的 `_unbound_fields` 互不相同 |
| B12 | 角色逻辑事后变异**共享基类** | L0/L1 | 已建实例冻结 | 基类新实例生效；**先实例化过的子类缓存不失效**，新子类实例保持旧 schema | 对照 `Base()._fields` 与 `Sub()._fields` |

### 5.2 B1：收集是首次实例化触发的惰性缓存

Probe 1（转录第 6–15 行）：

```text
RoleForm._unbound_fields before first instantiation: None
collected trace (name, creation_counter, field_class):
    [('username', 1, 'StringField'), ('role', 2, 'StringField')]
instance _fields keys: ['username', 'role']
type(f_a.username) = StringField | type(RoleForm.username) = UnboundField
second instantiation reuses the same cached list object: True
```

**可核验边界**：

- 类定义完成 ≠ 字段清单生成。在 import 阶段、配置阶段检查 `RoleForm._unbound_fields` 会得到 `None`；要检查“最终收集结果”必须先实例化（或显式调用一次 `FormMeta.__call__` 路径）。
- 同一类的后续实例复用**同一个 list 对象**（`RoleForm._unbound_fields is cache_obj` 为真）。框架不会为每个实例重新扫描；实例持有的是绑定后的 `_fields`，与类清单是两份对象。

### 5.3 B2：首次实例化后的类级增字段——旧实例冻结，且 `hasattr` 会骗人

Probe 2（转录第 20–34 行）在 `f_a = RoleForm()` 之后执行 `RoleForm.department = StringField()`：

```text
RoleForm._unbound_fields right after class assignment: None
old instance f_a keys: ['username', 'role']
'department' in f_a: False
hasattr(f_a, 'department'): True                       # ← 陷阱
type(f_a.department): UnboundField
f_a.department is RoleForm.department (the UnboundField): True
f_a['department'] raises KeyError: 'department'
f_a.department.data raises AttributeError: 'UnboundField' object has no attribute 'data'
new instance f_c keys: ['username', 'role', 'department']
type(f_c.department): StringField | f_c.department.data default: None
```

**解读与责任边界**：

- 类赋值经 [`FormMeta.__setattr__`](src/wtforms/form.py#L246-L254) 把清单作废；`f_c = RoleForm()` 触发重扫，新字段被绑定——**“复现/新增”只发生在赋值之后创建的实例上**。
- 旧实例 `f_a` 的 `_fields` 和实例 `__dict__` 都没有 `department`；但 `hasattr(f_a, "department")` 为 `True`，因为属性查找沿 MRO 落到了**类上新近加入的 `UnboundField`**。此时 `f_a.department` 是未绑定配方：没有 `.data`、不属于 `f_a._fields`、不会被 `process/validate/渲染` 触及。
- 管理后台含义：若在请求处理中给共享角色类动态加字段，**同一请求里已经构造的表单对象不会获得该字段**；而模板/代码若用 `hasattr(form, 'new_field')` 判断会得到错误的“字段存在”结论。正确判据永远是 `"new_field" in form`（查 `_fields`）或 `'new_field' in form._fields`。

仓库等价测试：[`tests/test_form.py:97-114`](tests/test_form.py#L97-L114) `test_form_meta_monkeypatch` 完整覆盖“实例化→加 b→再实例化含 b→删 a→再实例化只剩 b→下划线属性不收集”。

### 5.4 B3：删除子类覆盖 ≠ 删除字段——MRO 让基类字段复现

Probe 3 前半（转录第 39–48 行）：

```python
class BaseRoleForm(Form):
    email = StringField()     # creation_counter 较小
    audit = StringField()

class AdminRoleForm(BaseRoleForm):
    email = EmailField()      # 覆盖：新 UnboundField，counter 更大
    perms = StringField()
```

```text
Admin collected trace: [('audit', 5, 'StringField'),
                       ('email', 6, 'EmailField'),
                       ('perms', 7, 'StringField')]
email cache entry is AdminRoleForm.email (the override): True
after 'del AdminRoleForm.email', Admin cache: None
Admin rebuilt keys: ['email', 'audit', 'perms']
rebuilt email entry is BaseRoleForm.email: True
type(a2.email) after rebuild: StringField
```

**可核验边界**：

- 收集时 `dir(Admin)` 里 `email` 只有一个名字，`getattr` 按 MRO 取到 `AdminRoleForm.email`（`EmailField` 配方）；基类的 `StringField` 配方在子类清单中**不出现**，但仍存活于 `BaseRoleForm.__dict__` 和基类自己的清单。
- `del AdminRoleForm.email` 删的只是**子类 `__dict__` 里的覆盖项**并清空子类缓存；重建时 MRO 继续向下找到 `BaseRoleForm.email`——于是 `email` “复现”，但**类型从 `EmailField` 变回 `StringField`**，且因基类配方的 `creation_counter` 更小，排序也从原来的 `audit, email, perms` 变成 `email, audit, perms`。
- 仓库测试 [`test_form_meta_subclassing`](tests/test_form.py#L117-L132) 锁定同一事实：`A.c is not B.c`（覆盖产生新对象），且 `B._unbound_fields == [("a", B.a), ("b", B.b), ("c", B.c)]`。

### 5.5 B4：缓存失效不沿继承链传播——最隐蔽的“删除后仍复现”

紧接 B3，Probe 3 后半删除基类属性（转录第 49–60 行）：

```text
after 'del BaseRoleForm.email':
  BaseRoleForm._unbound_fields is None: True
  AdminRoleForm._unbound_fields is not None: True      # ← 子类缓存没被清
  hasattr(AdminRoleForm, 'email'): False               # ← 类属性已沿 MRO 全部消失
fresh Admin instance a3 keys: ['email', 'audit', 'perms']
a3['email'] type (stale cached reference): StringField
fresh Base instance keys: ['audit']
```

机制：

1. `del BaseRoleForm.email` 触发的是 **`FormMeta.__delattr__(BaseRoleForm, ...)`**，只执行 `BaseRoleForm._unbound_fields = None` 并删除基类类字典项；元类钩子**不知道也不遍历子类**。
2. 而 `a2 = AdminRoleForm()` 在删除前刚刚重建过 `AdminRoleForm._unbound_fields`，其中 `('email', BaseRoleForm.email)` 元组**直接持有基类 `UnboundField` 对象的引用**。
3. 因此 `a3 = AdminRoleForm()` 时 `AdminRoleForm._unbound_fields is not None`，元类跳过扫描，直接用陈旧清单绑定——尽管此时 `hasattr(AdminRoleForm, 'email')` 已经是 `False`。
4. 同期新建的 `BaseRoleForm()` 因缓存为 `None` 而重扫，只剩 `audit`。

**这是“字段消失与复现”最需要写进排查手册的边界**：类属性删除的可见性对“重新扫描的类”立即生效，对“持有旧缓存清单的子类”要等到该子类缓存被自己的元类钩子清空（即对**子类本身**做过非下划线类属性增删）才生效。可核验判据就是同时打印两个类的 `_unbound_fields is None` 与清单内对象身份。

### 5.6 B5/B6：多重继承——重名看 MRO，顺序看计数器

Probe 4 第一组（转录第 65–71 行）验证菱形继承的名字决胜：

```python
class Left(Form):
    shared = StringField()
    left_only = StringField()

class Right(Form):
    shared = IntegerField()     # 同名，MRO 中 Left 在前
    right_only = StringField()

class Diamond(Left, Right):
    pass
```

```text
Diamond MRO: ['Diamond', 'Left', 'Right', 'Form', 'BaseForm', 'object']
Diamond collected order: ['shared', 'left_only', 'right_only']
shared slot is Left.shared: True | is Right.shared: False
bound d.shared type: StringField
```

即：多继承下重名字段**按 C3 MRO 取第一个可解析的类属性**，败者完全不进入清单（不是“合并两个字段”）。

第二组（转录第 72–78 行）验证顺序规则与直觉相反：

```python
class MixinA(Form):
    a_field = StringField()   # counter 12（最终被覆盖，不进 RoleDerived 清单）
    b_field = StringField()   # counter 13
class MixinB(Form):
    c_field = StringField()   # counter 14
class RoleDerived(MixinA, MixinB):
    d_field = StringField()   # counter 15
    a_field = IntegerField()  # 覆盖：counter 16（最新）
```

```text
RoleDerived trace: [('b_field', 13, 'StringField'),
                    ('c_field', 14, 'StringField'),
                    ('d_field', 15, 'StringField'),
                    ('a_field', 16, 'IntegerField')]
RoleDerived instance order: ['b_field', 'c_field', 'd_field', 'a_field']
```

`a_field` 在 `MixinA` 中声明于最前、在 `RoleDerived` 类体中也先于……不，它在子类类体中位于 `d_field` 之后且是覆盖定义；无论按 MRO 拼接（期望 `a,b,c,d`）还是按子类声明（期望 `d,a,...`）都得不到实测顺序。真实顺序只由排序键 `(creation_counter, name)` 决定：**覆盖产生的新 `UnboundField` 拿到当前最大计数器，因此被排到最后**。

同计数器 tie-break 也被实测与仓库测试锁定：把同一个 `UnboundField` 对象别名赋给新名字 `RoleDerived.cherry = RoleDerived.b_field`（共享 counter 13），重扫后顺序为 `['b_field', 'cherry', 'c_field', 'd_field', 'a_field']`——同 counter 按名字字母序（[`tests/test_form.py:257-260`](tests/test_form.py#L257-L260) 用 `kiwi/apple/strawberry` 锁定同一稳定排序）。仓库测试 [`test_ordered_fields`](tests/test_form.py#L244-L260) 还展示了运行期重赋 `MyForm.strawberry = StringField()` 会让该字段因新计数器从首位移到末位（第 255–256 行断言 `['kiwi', 'apple', 'strawberry']`）。

**管理后台含义**：通过多重继承组合“角色 Mixin”时，不要依赖 MRO/书写顺序推断表单字段顺序；需要稳定顺序应：

- 在最终角色类的类体中按期望顺序定义字段（但跨父类字段仍按各自计数器穿插），或
- 显式控制：用 `BaseForm(OrderedDict(...))` 构造（[`docs/forms.rst:303-304`](docs/forms.rst#L303-L304) 明确 BaseForm 按 dict 产出顺序迭代），或
- 在类定义后**重建并排序** `Cls._unbound_fields`（内部手段，需自行承担缓存语义），或
- 用字段的 `creation_counter` 不可靠（全局共享、受导入顺序影响）——不要把它当业务排序键。

### 5.7 B7：实例级删除——只裁剪当前实例，且有 `None` 掩码

Probe 5（转录第 83–104 行）以带 `DataRequired` 的 `UserForm` 验证完整可见性链：

```python
class UserForm(Form):
    username = StringField(validators=[DataRequired()])
    role = StringField()

empty = UserForm()
empty.validate()          # False，errors keys: ['username']

del empty.username
# 'username' in empty: False
# empty.username is None: True
# iteration keys: ['role']
# empty.data: {'role': None}
# empty['username'] -> KeyError
# empty.validate() after deletion: True | errors: {}
# 再次 del empty.username 不报错（幂等），empty.username 仍为 None
# isinstance(UserForm.username, UnboundField)  → True（类未受影响）
# UserForm().username 是绑定 StringField（新实例复现）
```

渲染侧同样可核验：删除前渲染整表 HTML 含 `name="username"`，删除后 `"".join(str(field()) for field in empty)` 不再含该串（转录第 85、103 行；`str(field)` 走 [`Field.__str__`](src/wtforms/fields/core.py#L152-L157) → widget 渲染）。

要点：

- 实例删除是**合法受支持**的裁剪手段（`Form` 专门实现了 `__delitem__/__delattr__`），语义是“从 `_fields` 移除 + 实例属性置 `None`”。
- 它同时改变：迭代/模板遍历、`form.data`、`form.errors`、`form.validate()`（[`Form.validate`](src/wtforms/form.py#L364-L369) 只反射现存 `_fields` 的 `validate_<name>`）、`populate_obj`、渲染。
- 它**不改变类**、不影响其他实例；新 `UserForm()` 中 `username` 完整复现。
- 删除后若再调用 `form.process(...)`，循环只遍历现存 `_fields`，被删字段不会被重新处理——但注意 `Form.__init__` 里的自动 `process` 只在构造时发生一次，后续数据刷新需显式调用。

### 5.8 B8/B9：实例级新增——官方通道封禁，裸改 `_fields` 会分裂

Probe 6（转录第 109–127 行）：

```text
f['nick'] = StringField() -> TypeError:
    Fields may not be added to Form instances, only classes.

# 绕过守卫，手动绑定并写入 _fields：
nick_bound = StringField().bind(form=f, name="nick")
f._fields["nick"] = nick_bound
keys: ['username', 'role', 'nick']
f['nick'] is nick_bound: True
hasattr(f, 'nick'): False                          # 属性视图看不到
f['nick'].data before process -> AttributeError:
    'StringField' object has no attribute 'data'    # process 未运行
f.process(PostData({"nick": ["neo"], ...}))
f['nick'].data = neo
f.nick -> AttributeError: 'UserForm' object has no attribute 'nick'

# 先 del f.username 再裸加同名键：
g.username is None: True ; g["username"] is replacement   # None 掩码未被 lifted

# 不删直接替换 _fields 条目：
h['username'] is replacement_h: True
h.username is the ORIGINAL bound field: True             # 两个入口指向不同对象
```

机制结论：

- `Form.__setitem__` 的 `TypeError` 是**设计上的责任边界**：声明式表单的 schema 归类所有，实例只承载状态。
- `form._fields` 是普通 `OrderedDict`，语言层面可裸写；但 `Form` 的属性访问依赖构造时写入的实例 `__dict__` 快照。裸注入新键不会同步实例属性，于是**映射协议（`form['x']`、迭代、校验、`data`）与属性协议（`form.x`、模板 `form.x`）不一致**；替换已有键而不 `setattr` 会让 `form.x` 继续指向旧绑定对象（其 `.data/.errors` 与 `form['x']` 脱节）。
- 新绑定的字段未经 `process` 时连 `.data` 属性都不存在（`Field.data` 在 [`Field.process`](src/wtforms/fields/core.py#L379-L391) 中才赋值）；即使裸注入，也必须自行 `field.process(...)` 或对整个表单再次 `form.process(...)`。
- 因此裸改 `_fields` 只适用于框架扩展/库代码，应用层不应依赖。

### 5.9 B10：`BaseForm` 是“逐实例动态字段集”的官方出口

Probe 7（转录第 132–138 行）：

```python
bf = BaseForm({"a": StringField(), "b": IntegerField()})
bf["c"] = StringField()          # BaseForm.__setitem__ 立即 bind
bf.process(PostData({"a": ["x"], "b": ["2"], "c": ["y"]}))
bf.data == {'a': 'x', 'b': 2, 'c': 'y'}
del bf["b"]
bf.data == {'a': 'x', 'c': 'y'}
```

`BaseForm` 没有元类收集/缓存、没有类属性遮蔽、没有内联 `validate_*` 反射、不自动 `process`（[`docs/forms.rst:248-259`](docs/forms.rst#L248-L259)），字段集合完全由构造时传入的 mapping/序列决定，且 `__setitem__` 就是绑定入口（[`form.py:69-71`](src/wtforms/form.py#L69-L71)）。**当角色字段集在请求时才确定、或需要逐实例增删时，`BaseForm` + 显式 `process` 是语义最干净的路径**；代价是顺序由传入 dict 决定、校验器需显式挂载。

### 5.10 B11/B12：角色派生的两种架构命运

Probe 8 前半演示推荐的“角色→类工厂”（转录第 143–150 行）：

```python
ROLE_SCHEMAS = {
    "admin":  {"username": StringField, "role": StringField, "totp": StringField},
    "editor": {"username": StringField, "role": StringField},
    "viewer": {"username": StringField},
}
def role_form_class(role):
    if role not in role_classes:
        attrs = {name: field_cls() for name, field_cls in ROLE_SCHEMAS[role].items()}
        role_classes[role] = type(f"RoleForm_{role}", (Form,), attrs)
    return role_classes[role]
```

```text
admin keys: ['username', 'role', 'totp']
editor keys: ['username', 'role']
AdminForm.audit_log = StringField()
  in-flight admin instance keys: ['username', 'role', 'totp']
  NEW admin instance keys: ['username', 'role', 'totp', 'audit_log']
  editor new instance keys: ['username', 'role']
```

每个角色拥有**独立类与独立缓存**；对 `AdminForm` 的类级变更只影响 admin 角色的未来实例，不泄漏到 editor/viewer。

Probe 8 后半演示“共享基类事后变异”的缓存不传播陷阱（转录第 151–159 行）：

```python
class SharedRoleBase(Form):
    username = StringField()
class AdminRole(SharedRoleBase):
    admin_only = StringField()
class ViewerRole(SharedRoleBase):
    viewer_only = StringField()

AdminRole(); ViewerRole()                    # 先把两个子类缓存 priming
SharedRoleBase.tenant_id = StringField()      # 事后变异共享基类
```

```text
fresh SharedRoleBase instance keys: ['username', 'tenant_id']
AdminRole cached keys (unchanged): ['username', 'admin_only']
ViewerRole cached keys (unchanged): ['username', 'viewer_only']
fresh AdminRole instance keys: ['username', 'admin_only']
fresh ViewerRole instance keys: ['username', 'viewer_only']
```

即：在多角色共享基类上**运行期**加字段，基类的新实例能看到，而**已经实例化过的角色子类**因缓存未失效、新实例也保持旧 schema——同一套“按角色派生”代码可能出现“基类表单有新字段、角色表单没有”的不一致，且很难通过重启以外的方式自愈（除非对每个子类本身做一次类属性增删来清缓存）。

---

## 6. 责任边界：类级覆盖 vs 实例级修改

### 6.1 责任矩阵

| 职责 | 合法手段（框架支持） | 作用范围 | 失效/可见性语义 | 归属层 |
|---|---|---|---|---|
| 定义角色字段 schema、字段类型/校验器/标签 | 类体声明 `x = SomeField(...)`；或角色工厂 `type(name, (Form,), attrs)` | 该类及其子类的**未来实例** | 首次实例化收集；类属性增删触发本类缓存重建 | **类级（应用的表单定义/角色注册表）** |
| 子类覆盖父类字段 | 子类类体重新声明同名 `x = OtherField()` | 子类 MRO 赢家；父类清单不变 | 覆盖对象 `creation_counter` 更大 → 排序后移 | 类级 |
| 移除某角色的字段 | 在**该角色类**上 `del RoleForm.x`（或工厂生成时就不含） | 该角色类未来实例 | 清本类缓存；若删的是子类覆盖，MRO 可能露出基类字段 | 类级 |
| 改变字段顺序 | 类体按序声明（同层内有效）；或 `BaseForm` 有序 dict；或显式重排 `_unbound_fields`（内部） | 未来实例 | 排序键 `(counter, name)` | 类级 |
| 提供本次请求数据 / 执行校验 | `form.process(formdata, obj=..., data=...)`、`form.validate()` | 当前实例 | 遍历当前 `_fields` | **实例级（视图/控制器）** |
| 读取/修改字段值与错误 | `form.x.data`、`form.x.errors`、`form.data`、`form.errors` | 当前实例 | 绑定字段对象状态 | 实例级 |
| 临时裁剪当前实例的某个字段（如某动作下隐藏） | `del form.x` 或 `del form[x]`（受支持，`None` 掩码、幂等） | **仅当前实例** | `_fields` 移除 + 属性 `None`；不影响类/其他实例/新实例 | 实例级 |
| 向 `Form` 实例增加字段 | **无支持 API**：`form[name] = ...` 抛 `TypeError` | — | 设计上归属类级 | （禁止跨层） |
| 逐请求动态字段集合 | `BaseForm({...})` 构造 + `form[name]=ub` + `process` | 当前实例 | 容器即 schema，dict 顺序即迭代顺序 | 实例级（BaseForm 模式） |
| 直接操作 `form._fields` | 仅框架/库扩展 | 当前实例 | 绕过属性遮蔽与 process 契约，易分裂 | 内部边界，应用避免 |
| 运行期修改共享 Form 类 | 元类钩子允许，但属于**全局 schema 变更** | 本类未来实例；**不传播子类缓存**；已建实例冻结 | 缓存置 `None` 后重扫；并发请求下类状态共享 | 类级，但应限启动期/配置期 |

### 6.2 判定一条“字段异常”属于哪层的检查顺序

遇到“后台某角色表单字段消失/复现/顺序不对”，按此顺序可在几分钟内定位责任层（全部可在 `python3 -I` 下用探针方式核验）：

1. **看类清单**：`print(RoleForm._unbound_fields)`——
   - `None`：该类还没实例化过，或刚发生过类属性增删、等待下次实例化重建；
   - 清单里有没有目标名字、对应哪个 `UnboundField`（`ub.field_class.__name__`、`ub.creation_counter`）。
2. **看 MRO 决胜**：`RoleForm.name` 与各祖先 `__dict__['name']` 的身份关系；`dict(RoleForm._unbound_fields)['name'] is getattr(RoleForm, 'name')` 是否成立。
3. **看实例三件套**：`list(form._fields)`（映射/迭代/校验事实源）、`form.__dict__` 中的键与值类型（绑定字段还是 `None`）、`type(form.name)`（属性通道）。三者不一致即实例级裸改/删除掩码问题。
4. **看时间线**：类是否在**首个实例创建之后**被 `setattr/delattr` 过？出问题的 `form` 是在变异前还是变异后构造？涉及的子类是否在基类变异前已实例化（缓存陈旧）？
5. **看顺序键**：打印 `[(n, ub.creation_counter) for n, ub in Cls._unbound_fields]`，按 `(counter, name)` 复核；怀疑全局计数器干扰时，改用 `BaseForm` 或显式排序。
6. **复现实验**：用[附录 A](#附录-a验证脚本全文)脚本的最小类复现，或直接跑仓库 `tests/test_form.py` 中对应用例确认框架行为未变。

### 6.3 责任划分的原则表述

- **类级回答“这个角色的表单应该有哪些字段、以什么类型和顺序”**：它是** schema 责任**，生命周期应与角色配置一致——在进程启动/角色配置加载时通过类定义或角色工厂一次性确定，类对象按角色缓存复用。元类提供的“事后增删 + 缓存失效”是**机制能力**，不是请求期业务 API；它的失效粒度是“单个类”，时间粒度是“下一次实例化”。
- **实例级回答“这次请求里字段的数据、校验结果与临时可见性”**：它是**状态责任**，随请求生灭。实例可以删除字段做按动作裁剪（框架明确实现并测试），但不能新增声明式字段（`Form.__setitem__` 明确拒绝）；需要动态集合时用 `BaseForm` 把 schema 变成构造参数。
- **框架边界**：`Form`（声明式、类属性收集、定义序排序、内联校验、构造即 process）与 `BaseForm`（显式字段容器、dict 序、手动 process）是两套被文档明确区分的范式（[`docs/forms.rst:248-259`](docs/forms.rst#L248-L259)）。跨范式混用（在 `Form` 实例上裸操作 `_fields`）是所有“属性看得见/映射看不见”类 bug 的根源。

---

## 7. 管理后台角色派生的推荐形态与反模式

### 7.1 推荐形态一：角色 schema 注册表 + 按角色缓存的类工厂（覆盖绝大多数后台场景）

```python
# 角色字段配置（声明即数据；字段对象在工厂内构造，每个角色类独立收集）
ROLE_FORM_SCHEMAS = {
    "admin": [
        ("username", StringField, dict(validators=[DataRequired()])),
        ("role", StringField),
        ("totp", StringField),
    ],
    "editor": [
        ("username", StringField, dict(validators=[DataRequired()])),
        ("role", StringField),
    ],
    "viewer": [
        ("username", StringField, dict()),
    ],
}

_role_form_classes = {}

def get_role_form_class(role: str):
    if role not in _role_form_classes:
        attrs = {
            name: field_cls(**kwargs)      # 调用即产生 UnboundField
            for name, field_cls, kwargs in ROLE_FORM_SCHEMAS[role]
        }
        # 若需要角色专属 validate_<name> / Meta，可在此注入 attrs
        _role_form_classes[role] = type(f"RoleForm_{role}", (Form,), attrs)
    return _role_form_classes[role]

# 视图层：每请求只实例化，不修改类
form_cls = get_role_form_class(current_user.role)
form = form_cls(request.form, obj=user)   # 构造即 process
if form.validate():
    ...
```

该形态直接消除第 5 节的 B2/B4/B12 类陷阱：schema 在类创建时定型，收集顺序就是注册表列表顺序在**该类内部**的 counter 顺序（工厂按列表顺序构造字段）；角色间类与缓存完全隔离；请求路径上没有任何类变异。

若后台需要“同一角色在不同动作（新建/编辑/审计）下字段不同”，优先用**多个具名类**（`AdminCreateForm`、`AdminEditForm`）或在实例上 `del form.field` 做裁剪（B7），而不是运行期改同一个类。

### 7.2 推荐形态二：逐请求完全动态字段集 → `BaseForm`

当字段来自数据库/功能开关/租户配置，无法在进程启动期枚举时：

```python
fields = {name: field_cls(**kw) for name, field_cls, kw in dynamic_specs}
form = BaseForm(fields, prefix=prefix)
form.process(request.form, obj=target)   # BaseForm 不自动 process
# 需要内联校验时，把校验器放进字段 validators；或自行调用字段 validate
```

需要在已构造的 `BaseForm` 上追加字段时用 `form["extra"] = StringField()`（立即绑定），随后 `form.process(...)` 让新字段参与处理；删除用 `del form["name"]`。

### 7.3 实例级裁剪的正确用法

```python
form = AdminForm(request.form)
if current_user.role != "superadmin":
    del form.totp          # 本实例不渲染、不校验、不出现在 form.data
# 注意：模板/代码统一用 form.totp 时它是 None；
# 若需判断字段是否仍在表单中，用 "totp" in form
```

### 7.4 反模式 → 症状 → 根因 → 核验

| 反模式 | 典型症状 | 根因（本报告边界） | 核验/修复 |
|---|---|---|---|
| 请求视图里 `RoleForm.extra = StringField()` 后立即 `RoleForm(...)`，但同请求早先已建过表单 | 早先的表单没有 extra；模板里 `hasattr(form,'extra')` 却为真，`form.extra.data` 报错 | B2：旧实例冻结；属性穿透到类级 UnboundField | 类变异移到启动期/工厂；判断用 `"extra" in form` |
| 多角色共用 `BaseRoleForm`，按角色 `BaseRoleForm.x = ...` | 角色串字段；A 角色的字段出现在 B 角色 | 类是进程级共享对象；类赋值影响所有 MRO 能解析到该属性的类 | 每角色独立子类/工厂（7.1） |
| 先实例化 `AdminForm`，再 `del BaseRoleForm.email` | 基类表单无 email，Admin 新实例仍有 email | B4：子类 `_unbound_fields` 缓存不随基类删除失效，清单持有旧 UB 引用 | 删字段应在角色类上操作或重建角色类；必要时对相关子类 `delattr`/重赋触发清缓存 |
| 用 Mixin 多继承拼角色表单，按 MRO/书写顺序预期字段排列 | 渲染顺序与预期不符，覆盖字段跑到末尾 | B6：排序按全局 `creation_counter`，覆盖对象 counter 最新 | 显式顺序：BaseForm 有序 dict / 工厂内按序 / 重排清单 |
| `form["new"] = StringField()`（声明式 Form） | `TypeError: Fields may not be added to Form instances, only classes.` | B8：`Form.__setitem__` 被显式封禁 | 改类或改用 BaseForm |
| 直接 `form._fields["x"] = bound` 后用 `form.x` | `form['x']` 有值、`form.x` `AttributeError`/旧对象；`.data` 缺失 | B9：未同步实例属性、未 process | 不要裸改；用 BaseForm 或 `del`+重建表单 |
| `del form.x` 后又把字段塞回 `_fields` | `form['x']` 是新字段但 `form.x is None` | B9：`__delitem__` 写入的 None 实例掩码未被解除 | 重新构造表单，或同时 `setattr(form, 'x', bound)` 并 `process`（不推荐） |
| 在类上 `Cls._unbound_fields.append(...)` 直接塞元组 | 偶尔生效但顺序/去重/失效行为不可控；与元类缓存状态打架 | L1 是内部缓存，元类只在 `None` 时重建 | 走类属性增删让元类重建；或用 BaseForm |
| 用 `creation_counter` 做业务排序 | 调整导入顺序/新增无关表单后字段顺序变化 | 计数器是进程全局构造序号 | 用显式顺序机制 |

---

## 8. 自行复验与证据索引

### 8.1 运行验证脚本

脚本为[附录 A](#附录-a验证脚本全文)的自包含探针（仅依赖仓库 `src/` 与已安装的 MarkupSafe）。将其保存为 `verify_boundaries.py` 后：

```bash
# 在仓库根目录；脚本内 REPO_SRC 指向本分析仓库的 src 绝对路径
python3 -I verify_boundaries.py | tee /tmp/wtforms-verify/output.txt
# 期望末行：ALL 48 ASSERTIONS PASSED（退出码 0）
```

若脚本放在仓库内并希望复用环境，也可：

```bash
PYTHONPATH=src python3 verify_boundaries.py
```

### 8.2 仓库测试基线

```bash
PYTHONPATH=src python3 -m pytest tests/test_form.py -q   # 24 passed
PYTHONPATH=src python3 -m pytest -q                    # 563 passed
```

与本报告边界直接对应的仓库测试：

| 报告边界 | 仓库测试 |
|---|---|
| B1/B2 缓存惰性、类级增删失效、下划线不收集 | [`tests/test_form.py:97-114`](tests/test_form.py#L97-L114) `test_form_meta_monkeypatch` |
| B3 继承收集与覆盖对象身份 | [`tests/test_form.py:117-132`](tests/test_form.py#L117-L132) `test_form_meta_subclassing` |
| Meta 重赋值重建 | [`tests/test_form.py:135-151`](tests/test_form.py#L135-L151) `test_form_meta_class_meta_reassign` |
| B8 实例加字段被禁 | [`tests/test_form.py:211-214`](tests/test_form.py#L211-L214) `test_field_adding_disabled` |
| B7 实例删除与幂等 | [`tests/test_form.py:217-241`](tests/test_form.py#L217-L241) `test_field_removal` / `test_delattr_idempotency` |
| B6 排序与 counter/名字 tie-break | [`tests/test_form.py:244-260`](tests/test_form.py#L244-L260) `test_ordered_fields` |
| B10 BaseForm 动态增删/处理 | [`tests/test_form.py:46-68`](tests/test_form.py#L46-L68) `test_baseform_field_removal` / `test_baseform_field_adding` |

### 8.3 源码索引

| 机制 | 位置 |
|---|---|
| 元类收集/缓存/失效 | [`src/wtforms/form.py:197-263`](src/wtforms/form.py#L197-L263) |
| `Form.__init__` 绑定 + 实例属性遮蔽 + process | [`src/wtforms/form.py:277-326`](src/wtforms/form.py#L277-L326) |
| 实例删除/封禁加字段 | [`src/wtforms/form.py:328-345`](src/wtforms/form.py#L328-L345) |
| `BaseForm` 容器与绑定循环 | [`src/wtforms/form.py:20-75`](src/wtforms/form.py#L20-L75) |
| `process/validate/data/errors` 遍历 `_fields` | [`src/wtforms/form.py:88-194`](src/wtforms/form.py#L88-L194) |
| Meta 绑定与动态 Meta | [`src/wtforms/meta.py:14-28`](src/wtforms/meta.py#L14-L28)、[`form.py:237-242`](src/wtforms/form.py#L237-L242) |
| `Field.__new__` 双态 / `UnboundField` 与计数器 / `bind` | [`src/wtforms/fields/core.py:28-32`](src/wtforms/fields/core.py#L28-L32)、[`403-427`](src/wtforms/fields/core.py#L403-L427) |
| 字段渲染入口 | [`src/wtforms/fields/core.py:152-179`](src/wtforms/fields/core.py#L152-L179) |
| 官方文档：继承语义 / BaseForm 动态容器 | [`docs/forms.rst:116-121`](docs/forms.rst#L116-L121)、[`248-259`](docs/forms.rst#L248-L259) |

---

## 附录 A：验证脚本全文

> 运行环境：Python 3.12.3，WTForms 3.3.2（仓库 `src/`），MarkupSafe 2.1.5。脚本中 `REPO_SRC` 为本次分析仓库的绝对路径，复用时改为你的检出路径即可。

```python
"""
Verifiable boundary probes for:
  wtforms-dynamic-field-inheritance.md

Run:
    python3 -I /tmp/wtforms-verify/verify_boundaries.py

The script inserts the repository's src/ on sys.path itself, so it can be run
from any cwd. Every claimed boundary is both printed as a trace and asserted.
"""
import sys

REPO_SRC = "/srv/fb2/morning2011/0193-wtforms-9-78400e39/src"
sys.path.insert(0, REPO_SRC)

import wtforms  # noqa: E402
from wtforms.fields import EmailField  # noqa: E402
from wtforms.fields import IntegerField  # noqa: E402
from wtforms.fields import StringField  # noqa: E402
from wtforms.fields.core import UnboundField  # noqa: E402
from wtforms.form import BaseForm  # noqa: E402
from wtforms.form import Form  # noqa: E402
from wtforms.validators import DataRequired  # noqa: E402

CHECKS = []


def check(label, cond):
    CHECKS.append((label, bool(cond)))
    print(f"  ASSERT {'PASS' if cond else 'FAIL'}: {label}")
    if not cond:
        raise AssertionError(label)


def step(title):
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


class PostData(dict):
    """Minimal multidict stand-in supporting getlist()."""

    def getlist(self, key):
        value = self.get(key, [])
        if not isinstance(value, (list, tuple)):
            value = [value]
        return value


def cache_keys(cls):
    return [name for name, _ub in (cls._unbound_fields or [])]


def cache_trace(cls):
    return [
        (name, ub.creation_counter, ub.field_class.__name__)
        for name, ub in (cls._unbound_fields or [])
    ]


print(f"python {sys.version.split()[0]} | wtforms {wtforms.__version__} | {wtforms.__file__}")

# ---------------------------------------------------------------------------
# Probe 1: collection is lazy on FIRST instantiation; cache is class-level.
# ---------------------------------------------------------------------------
step("1. Field collection happens on first FormMeta.__call__; _unbound_fields is a per-class cache")


class RoleForm(Form):
    username = StringField()
    role = StringField()


print("RoleForm._unbound_fields before first instantiation:", RoleForm._unbound_fields)
check("cache starts as None", RoleForm._unbound_fields is None)

f_a = RoleForm()
cache_obj = RoleForm._unbound_fields
print("collected trace (name, creation_counter, field_class):", cache_trace(RoleForm))
print("instance _fields keys:", list(f_a._fields))
print("type(f_a.username) =", type(f_a.username).__name__,
      "| type(RoleForm.username) =", type(RoleForm.username).__name__)
check("cache populated after first instantiation", RoleForm._unbound_fields is not None)
check("cached entries are (name, UnboundField)",
      all(isinstance(ub, UnboundField) for _n, ub in cache_obj))
check("instance attribute is a BOUND field", isinstance(f_a.username, StringField))
check("class attribute remains the UNBOUND field", isinstance(RoleForm.username, UnboundField))

f_b = RoleForm()
check("second instantiation reuses the same cached list object",
      RoleForm._unbound_fields is cache_obj)

# ---------------------------------------------------------------------------
# Probe 2: class-level add after first instantiation invalidates the cache;
# existing instance stays frozen; its attribute lookup leaks the UnboundField.
# ---------------------------------------------------------------------------
step("2. Class-level add after first instantiation: cache invalidated; old instance frozen")

RoleForm.department = StringField()
print("RoleForm._unbound_fields right after class assignment:", RoleForm._unbound_fields)
check("metaclass __setattr__ clears the cache", RoleForm._unbound_fields is None)

print("old instance f_a keys:", list(f_a._fields))
print("'department' in f_a:", "department" in f_a)
print("hasattr(f_a, 'department'):", hasattr(f_a, "department"))
print("type(f_a.department):", type(f_a.department).__name__)
print("f_a.department is RoleForm.department (the UnboundField):",
      f_a.department is RoleForm.department)
try:
    f_a["department"]
except KeyError as exc:
    print("f_a['department'] raises KeyError:", exc)
try:
    f_a.department.data
except AttributeError as exc:
    print("f_a.department.data raises AttributeError:", exc)

check("old instance _fields does not contain the new class field",
      "department" not in f_a._fields)
check("old instance attribute resolution leaks the class UnboundField",
      f_a.department is RoleForm.department)

f_c = RoleForm()
print("new instance f_c keys:", list(f_c._fields))
print("type(f_c.department):", type(f_c.department).__name__,
      "| f_c.department.data default:", repr(f_c.department.data))
check("new instance picks up the added class field", "department" in f_c._fields)
check("new instance department is bound", isinstance(f_c.department, StringField))

# ---------------------------------------------------------------------------
# Probe 3: deleting a subclass override reveals the base field; deleting a base
# attribute later does NOT invalidate an already-rebuilt subclass cache.
# ---------------------------------------------------------------------------
step("3. Override / delete boundaries across inheritance (MRO resolution vs per-class cache)")


class BaseRoleForm(Form):
    email = StringField()
    audit = StringField()


class AdminRoleForm(BaseRoleForm):
    email = EmailField()
    perms = StringField()


a0 = AdminRoleForm()
print("Admin collected trace:", cache_trace(AdminRoleForm))
admin_email_ub = dict(AdminRoleForm._unbound_fields)["email"]
print("MRO:", [c.__name__ for c in AdminRoleForm.__mro__[:4]])
print("email cache entry is AdminRoleForm.email (the override):",
      admin_email_ub is AdminRoleForm.email)
check("subclass override wins the single 'email' collection slot",
      admin_email_ub is AdminRoleForm.email
      and admin_email_ub.field_class is EmailField)

del AdminRoleForm.email
print("after 'del AdminRoleForm.email', Admin cache:", AdminRoleForm._unbound_fields)
check("metaclass __delattr__ clears subclass cache", AdminRoleForm._unbound_fields is None)

a2 = AdminRoleForm()
email_ub_from_base = dict(AdminRoleForm._unbound_fields)["email"]
print("Admin rebuilt keys:", cache_keys(AdminRoleForm))
print("rebuilt email entry is BaseRoleForm.email:",
      email_ub_from_base is BaseRoleForm.email)
print("type(a2.email) after rebuild:", type(a2.email).__name__)
check("deleting the override makes MRO reveal the BASE field",
      email_ub_from_base is BaseRoleForm.email
      and isinstance(a2.email, StringField)
      and not isinstance(a2.email, EmailField))

del BaseRoleForm.email
base_cache_cleared = BaseRoleForm._unbound_fields is None
admin_cache_kept = AdminRoleForm._unbound_fields is not None
admin_has_email_attr = hasattr(AdminRoleForm, "email")
print("after 'del BaseRoleForm.email':")
print("  BaseRoleForm._unbound_fields is None:", base_cache_cleared)
print("  AdminRoleForm._unbound_fields is not None:", admin_cache_kept)
print("  hasattr(AdminRoleForm, 'email'):", admin_has_email_attr)
check("base deletion clears only the BASE cache", base_cache_cleared)
check("subclass cache survives base mutation (no invalidation propagation)",
      admin_cache_kept)
check("the email class attribute is gone through the whole MRO",
      not admin_has_email_attr)

a3 = AdminRoleForm()
b_new = BaseRoleForm()
print("fresh Admin instance a3 keys:", list(a3._fields))
print("a3['email'] type (stale cached reference):", type(a3["email"]).__name__)
print("fresh Base instance keys:", list(b_new._fields))
check("stale subclass cache still binds email on new Admin instances",
      "email" in a3._fields and isinstance(a3["email"], StringField))
check("fresh Base instances no longer have email", "email" not in b_new._fields)

# ---------------------------------------------------------------------------
# Probe 4: multiple inheritance: MRO decides the winning name; the SORT order
# is the global creation_counter, not MRO or definition concatenation.
# ---------------------------------------------------------------------------
step("4. Multiple inheritance: MRO winner for duplicate names; order by creation_counter")


class Left(Form):
    shared = StringField()
    left_only = StringField()


class Right(Form):
    shared = IntegerField()
    right_only = StringField()


class Diamond(Left, Right):
    pass


d = Diamond()
print("Diamond MRO:", [c.__name__ for c in Diamond.__mro__])
print("Diamond collected order:", cache_keys(Diamond))
diamond_entries = dict(Diamond._unbound_fields)
print("shared slot is Left.shared:", diamond_entries["shared"] is Left.shared,
      "| is Right.shared:", diamond_entries["shared"] is Right.shared)
print("bound d.shared type:", type(d.shared).__name__)
check("duplicate name collapses to the MRO-first class attribute",
      diamond_entries["shared"] is Left.shared)
check("Right.shared is never collected",
      Right.shared not in [ub for _n, ub in Diamond._unbound_fields])
print("dynamic Meta MRO:", [c.__name__ for c in Diamond._wtforms_meta.__mro__[:4]])


class MixinA(Form):
    a_field = StringField()
    b_field = StringField()


class MixinB(Form):
    c_field = StringField()


class RoleDerived(MixinA, MixinB):
    d_field = StringField()
    a_field = IntegerField()  # late override -> newest creation_counter


rd = RoleDerived()
print("RoleDerived MRO:", [c.__name__ for c in RoleDerived.__mro__[:5]])
print("RoleDerived trace:", cache_trace(RoleDerived))
print("RoleDerived instance order:", list(rd._fields))
check("order follows creation_counter, overriding declaration/MRO sequence",
      cache_keys(RoleDerived) == ["b_field", "c_field", "d_field", "a_field"])

# Same creation_counter tie-break by name (mirrors tests/test_form.py:259)
RoleDerived.cherry = RoleDerived.b_field  # alias the SAME UnboundField object
rd2 = RoleDerived()  # first instantiation after the assignment rebuilds cache
print("after alias assignment sharing one UnboundField counter:", cache_keys(RoleDerived))
print("rd2 instance order:", list(rd2._fields))
check("same-counter entries are tie-broken by field name",
      cache_keys(RoleDerived)[:2] == ["b_field", "cherry"])

# ---------------------------------------------------------------------------
# Probe 5: instance-level deletion changes per-instance visibility, iteration,
# data and validation; the class schema and other instances are untouched.
# ---------------------------------------------------------------------------
step("5. Instance-level deletion: per-instance visibility / validation boundary")


class UserForm(Form):
    username = StringField(validators=[DataRequired()])
    role = StringField()


empty = UserForm()
print("empty form validate():", empty.validate(), "| errors keys:", list(empty.errors))
check("missing required username fails validation",
      empty.validate() is False and "username" in empty.errors)

before_render = "".join(str(field()) for field in UserForm(username="bob"))
print("rendered form contains name=\"username\":", 'name="username"' in before_render)

del empty.username
print("after 'del empty.username':")
print("  'username' in empty:", "username" in empty)
print("  empty.username is None:", empty.username is None)
print("  iteration keys:", list(empty._fields))
print("  empty.data:", empty.data)
try:
    empty["username"]
except KeyError as exc:
    print("  empty['username'] raises KeyError:", exc)
print("  validate() after deletion:", empty.validate(), "| errors:", empty.errors)
check("deleted field leaves containment/iteration/data",
      "username" not in empty and list(empty.data) == ["role"])
check("deleted field is masked to None via instance attribute", empty.username is None)
check("validation skips removed field and passes",
      empty.validate() is True and empty.errors == {})

del empty.username  # idempotent, mirrors test_delattr_idempotency
check("repeated deletion is idempotent and keeps None mask", empty.username is None)

check("class still declares the UnboundField", isinstance(UserForm.username, UnboundField))
fresh = UserForm()
check("a fresh instance has username bound again",
      isinstance(fresh.username, StringField) and "username" in fresh._fields)

populated = UserForm(username="alice", role="admin")
print("populated.data:", populated.data)
check("constructor kwargs feed process() as data",
      populated.username.data == "alice" and populated.role.data == "admin")
del populated["role"]
print("after 'del populated[\"role\"]' keys:", list(populated._fields),
      "| populated.role:", populated.role)
check("mapping-style deletion uses the same removal path",
      "role" not in populated._fields and populated.role is None)

after_render = "".join(str(field()) for field in empty)
print("render of deleted-field form contains username:", 'name="username"' in after_render)
check("HTML rendering follows _fields and omits deleted field",
      'name="username"' not in after_render)

# ---------------------------------------------------------------------------
# Probe 6: Form forbids adding via mapping API; raw _fields injection works at
# dict level but diverges from attribute visibility and needs (re)processing.
# ---------------------------------------------------------------------------
step("6. Adding fields to a Form instance: supported API blocked; raw _fields diverges")

f = UserForm()
try:
    f["nick"] = StringField()
except TypeError as exc:
    print("f['nick'] = StringField() -> TypeError:", exc)
    check("Form.__setitem__ explicitly rejects instance field addition",
          "only classes" in str(exc))

nick_bound = StringField().bind(form=f, name="nick")
f._fields["nick"] = nick_bound  # bypass the Form mapping guard
print("after raw f._fields['nick'] injection: keys:", list(f._fields))
print("f['nick'] is injected bound field:", f["nick"] is nick_bound)
print("hasattr(f, 'nick') (no class attr, no instance attr):", hasattr(f, "nick"))
try:
    print("f['nick'].data before process:", f["nick"].data)
except AttributeError as exc:
    print("f['nick'].data before process -> AttributeError:", exc)
check("raw injection makes the field visible to mapping/iteration",
      "nick" in f and f["nick"] is nick_bound)
check("attribute access does NOT see the raw-injected field", not hasattr(f, "nick"))
check("unprocessed injected field has no .data yet",
      not hasattr(f["nick"], "data"))

f.process(PostData({"nick": ["neo"], "username": ["x"], "role": ["dev"]}))
print("after f.process(postdata): f['nick'].data =", f["nick"].data,
      "| f['username'].data =", f["username"].data)
check("reprocessing the form processes the injected field",
      f["nick"].data == "neo" and f["username"].data == "x")
try:
    print("f.nick after process ->", type(f.nick).__name__)
except AttributeError as exc:
    print("f.nick still raises AttributeError:", exc)

g = UserForm()
old_bound = g.username
del g.username
replacement = StringField().bind(form=g, name="username")
g._fields["username"] = replacement
print("delete-then-raw-readd: g['username'] is replacement:",
      g["username"] is replacement)
print("g.username is None (stale mask):", g.username is None)
check("raw re-add after del does not lift the None instance mask",
      g.username is None and g["username"] is replacement)

h = UserForm()
old_h = h.username
replacement_h = StringField().bind(form=h, name="username")
h._fields["username"] = replacement_h
print("replace _fields entry without updating instance attr:")
print("  h['username'] is replacement:", h["username"] is replacement_h)
print("  h.username is the ORIGINAL bound field:", h.username is old_h)
check("replacing _fields alone splits mapping vs attribute identity",
      h["username"] is replacement_h and h.username is old_h)

# ---------------------------------------------------------------------------
# Probe 7: BaseForm is the supported fully-dynamic container: dict collection,
# mapping add binds immediately, no declarative cache / no attribute shadowing.
# ---------------------------------------------------------------------------
step("7. BaseForm: explicit fields dict + mapping API is the supported dynamic path")

bf = BaseForm({"a": StringField(), "b": IntegerField()})
print("BaseForm keys:", list(bf._fields))
bf["c"] = StringField()  # BaseForm.__setitem__ binds immediately
print("after bf['c'] = StringField(): keys:", list(bf._fields),
      "| bf['c'] type:", type(bf["c"]).__name__)
check("BaseForm mapping addition binds the UnboundField immediately",
      isinstance(bf["c"], StringField))
bf.process(PostData({"a": ["x"], "b": ["2"], "c": ["y"]}))
print("bf.data:", bf.data)
check("BaseForm processes all dict/mapping fields",
      bf.data == {"a": "x", "b": 2, "c": "y"})
del bf["b"]
print("after del bf['b']: keys:", list(bf._fields), "| bf.data:", bf.data)
check("BaseForm mapping deletion removes the field from the container",
      "b" not in bf and bf.data == {"a": "x", "c": "y"})

# ---------------------------------------------------------------------------
# Probe 8: role-derived forms — class-per-role factory vs mutating a shared
# base class after roles were instantiated (cache invalidation is per-class,
# never propagated to subclasses; in-flight instances are frozen).
# ---------------------------------------------------------------------------
step("8. Admin role derivation: class-per-role factory vs shared-base mutation")

ROLE_SCHEMAS = {
    "admin": {"username": StringField, "role": StringField, "totp": StringField},
    "editor": {"username": StringField, "role": StringField},
    "viewer": {"username": StringField},
}
role_classes = {}


def role_form_class(role):
    if role not in role_classes:
        attrs = {name: field_cls() for name, field_cls in ROLE_SCHEMAS[role].items()}
        role_classes[role] = type(f"RoleForm_{role}", (Form,), attrs)
    return role_classes[role]


AdminForm = role_form_class("admin")
EditorForm = role_form_class("editor")
admin_live = AdminForm(username="admin-u")
editor_live = EditorForm(username="editor-u")
print("admin keys:", list(admin_live._fields),
      "| admin username data:", admin_live.username.data)
print("editor keys:", list(editor_live._fields))
check("each role gets an isolated collected schema",
      cache_keys(AdminForm) == ["username", "role", "totp"]
      and cache_keys(EditorForm) == ["username", "role"])

AdminForm.audit_log = StringField()
admin_role_new = AdminForm()  # rebuilds the invalidated Admin cache
print("after AdminForm.audit_log assignment:")
print("  in-flight admin instance keys:", list(admin_live._fields))
print("  NEW admin instance keys:", list(admin_role_new._fields))
print("  editor new instance keys:", list(EditorForm()._fields))
check("class-level add affects only future instances of that role class",
      "audit_log" not in admin_live._fields
      and "audit_log" in admin_role_new._fields
      and "audit_log" not in EditorForm()._fields)


class SharedRoleBase(Form):
    username = StringField()


class AdminRole(SharedRoleBase):
    admin_only = StringField()


class ViewerRole(SharedRoleBase):
    viewer_only = StringField()


AdminRole()
ViewerRole()  # prime both subclass caches
Admin_cache_before = cache_keys(AdminRole)
Viewer_cache_before = cache_keys(ViewerRole)
SharedRoleBase.tenant_id = StringField()  # mutate shared base AFTER priming
base_fresh = SharedRoleBase()  # rebuilds the base cache via a fresh instantiation
admin_fresh = AdminRole()  # subclass cache is still the primed list
viewer_fresh = ViewerRole()
print("after mutating SharedRoleBase.tenant_id post-priming:")
print("  fresh SharedRoleBase instance keys:", list(base_fresh._fields))
print("  AdminRole cached keys (unchanged):", cache_keys(AdminRole),
      "| before:", Admin_cache_before)
print("  ViewerRole cached keys (unchanged):", cache_keys(ViewerRole),
      "| before:", Viewer_cache_before)
print("  fresh AdminRole instance keys:", list(admin_fresh._fields))
print("  fresh ViewerRole instance keys:", list(viewer_fresh._fields))
check("mutating a base class is picked up by new BASE instances",
      "tenant_id" in base_fresh._fields)
check("subclass caches are not invalidated by base mutation",
      cache_keys(AdminRole) == Admin_cache_before
      and cache_keys(ViewerRole) == Viewer_cache_before
      and "tenant_id" not in cache_keys(AdminRole)
      and "tenant_id" not in cache_keys(ViewerRole))
check("fresh subclass instances keep the stale pre-mutation schema",
      "tenant_id" not in admin_fresh._fields
      and "tenant_id" not in viewer_fresh._fields)

print("\n" + "#" * 78)
print(f"ALL {len(CHECKS)} ASSERTIONS PASSED")
print("#" * 78)
```

---

## 附录 B：实测完整转录

命令：`cd /tmp/wtforms-verify && python3 -I verify_boundaries.py`（退出码 0；以下为 `output.txt` 原文，仅将长分隔线保留）。

```text
python 3.12.3 | wtforms 3.3.2 | /srv/fb2/morning2011/0193-wtforms-9-78400e39/src/wtforms/__init__.py

==============================================================================
1. Field collection happens on first FormMeta.__call__; _unbound_fields is a per-class cache
==============================================================================
RoleForm._unbound_fields before first instantiation: None
  ASSERT PASS: cache starts as None
collected trace (name, creation_counter, field_class): [('username', 1, 'StringField'), ('role', 2, 'StringField')]
instance _fields keys: ['username', 'role']
type(f_a.username) = StringField | type(RoleForm.username) = UnboundField
  ASSERT PASS: cache populated after first instantiation
  ASSERT PASS: cached entries are (name, UnboundField)
  ASSERT PASS: instance attribute is a BOUND field
  ASSERT PASS: class attribute remains the UNBOUND field
  ASSERT PASS: second instantiation reuses the same cached list object

==============================================================================
2. Class-level add after first instantiation: cache invalidated; old instance frozen
==============================================================================
RoleForm._unbound_fields right after class assignment: None
  ASSERT PASS: metaclass __setattr__ clears the cache
old instance f_a keys: ['username', 'role']
'department' in f_a: False
hasattr(f_a, 'department'): True
type(f_a.department): UnboundField
f_a.department is RoleForm.department (the UnboundField): True
f_a['department'] raises KeyError: 'department'
f_a.department.data raises AttributeError: 'UnboundField' object has no attribute 'data'
  ASSERT PASS: old instance _fields does not contain the new class field
  ASSERT PASS: old instance attribute resolution leaks the class UnboundField
new instance f_c keys: ['username', 'role', 'department']
type(f_c.department): StringField | f_c.department.data default: None
  ASSERT PASS: new instance picks up the added class field
  ASSERT PASS: new instance department is bound

==============================================================================
3. Override / delete boundaries across inheritance (MRO resolution vs per-class cache)
==============================================================================
Admin collected trace: [('audit', 5, 'StringField'), ('email', 6, 'EmailField'), ('perms', 7, 'StringField')]
MRO: ['AdminRoleForm', 'BaseRoleForm', 'Form', 'BaseForm']
email cache entry is AdminRoleForm.email (the override): True
  ASSERT PASS: subclass override wins the single 'email' collection slot
after 'del AdminRoleForm.email', Admin cache: None
  ASSERT PASS: metaclass __delattr__ clears subclass cache
Admin rebuilt keys: ['email', 'audit', 'perms']
rebuilt email entry is BaseRoleForm.email: True
type(a2.email) after rebuild: StringField
  ASSERT PASS: deleting the override makes MRO reveal the BASE field
after 'del BaseRoleForm.email':
  BaseRoleForm._unbound_fields is None: True
  AdminRoleForm._unbound_fields is not None: True
  hasattr(AdminRoleForm, 'email'): False
  ASSERT PASS: base deletion clears only the BASE cache
  ASSERT PASS: subclass cache survives base mutation (no invalidation propagation)
  ASSERT PASS: the email class attribute is gone through the whole MRO
fresh Admin instance a3 keys: ['email', 'audit', 'perms']
a3['email'] type (stale cached reference): StringField
fresh Base instance keys: ['audit']
  ASSERT PASS: stale subclass cache still binds email on new Admin instances
  ASSERT PASS: fresh Base instances no longer have email

==============================================================================
4. Multiple inheritance: MRO winner for duplicate names; order by creation_counter
==============================================================================
Diamond MRO: ['Diamond', 'Left', 'Right', 'Form', 'BaseForm', 'object']
Diamond collected order: ['shared', 'left_only', 'right_only']
shared slot is Left.shared: True | is Right.shared: False
bound d.shared type: StringField
  ASSERT PASS: duplicate name collapses to the MRO-first class attribute
  ASSERT PASS: Right.shared is never collected
dynamic Meta MRO: ['Meta', 'DefaultMeta', 'object']
RoleDerived MRO: ['RoleDerived', 'MixinA', 'MixinB', 'Form', 'BaseForm']
RoleDerived trace: [('b_field', 13, 'StringField'), ('c_field', 14, 'StringField'), ('d_field', 15, 'StringField'), ('a_field', 16, 'IntegerField')]
RoleDerived instance order: ['b_field', 'c_field', 'd_field', 'a_field']
  ASSERT PASS: order follows creation_counter, overriding declaration/MRO sequence
after alias assignment sharing one UnboundField counter: ['b_field', 'cherry', 'c_field', 'd_field', 'a_field']
rd2 instance order: ['b_field', 'cherry', 'c_field', 'd_field', 'a_field']
  ASSERT PASS: same-counter entries are tie-broken by field name

==============================================================================
5. Instance-level deletion: per-instance visibility / validation boundary
==============================================================================
empty form validate(): False | errors keys: ['username']
  ASSERT PASS: missing required username fails validation
rendered form contains name="username": True
after 'del empty.username':
  'username' in empty: False
  empty.username is None: True
  iteration keys: ['role']
  empty.data: {'role': None}
  empty['username'] raises KeyError: 'username'
  validate() after deletion: True | errors: {}
  ASSERT PASS: deleted field leaves containment/iteration/data
  ASSERT PASS: deleted field is masked to None via instance attribute
  ASSERT PASS: validation skips removed field and passes
  ASSERT PASS: repeated deletion is idempotent and keeps None mask
  ASSERT PASS: class still declares the UnboundField
  ASSERT PASS: a fresh instance has username bound again
populated.data: {'username': 'alice', 'role': 'admin'}
  ASSERT PASS: constructor kwargs feed process() as data
after 'del populated["role"]' keys: ['username'] | populated.role: None
  ASSERT PASS: mapping-style deletion uses the same removal path
render of deleted-field form contains username: False
  ASSERT PASS: HTML rendering follows _fields and omits deleted field

==============================================================================
6. Adding fields to a Form instance: supported API blocked; raw _fields diverges
==============================================================================
f['nick'] = StringField() -> TypeError: Fields may not be added to Form instances, only classes.
  ASSERT PASS: Form.__setitem__ explicitly rejects instance field addition
after raw f._fields['nick'] injection: keys: ['username', 'role', 'nick']
f['nick'] is injected bound field: True
hasattr(f, 'nick') (no class attr, no instance attr): False
f['nick'].data before process -> AttributeError: 'StringField' object has no attribute 'data'
  ASSERT PASS: raw injection makes the field visible to mapping/iteration
  ASSERT PASS: attribute access does NOT see the raw-injected field
  ASSERT PASS: unprocessed injected field has no .data yet
after f.process(postdata): f['nick'].data = neo | f['username'].data = x
  ASSERT PASS: reprocessing the form processes the injected field
f.nick still raises AttributeError: 'UserForm' object has no attribute 'nick'
delete-then-raw-readd: g['username'] is replacement: True
g.username is None (stale mask): True
  ASSERT PASS: raw re-add after del does not lift the None instance mask
replace _fields entry without updating instance attr:
  h['username'] is replacement: True
  h.username is the ORIGINAL bound field: True
  ASSERT PASS: replacing _fields alone splits mapping vs attribute identity

==============================================================================
7. BaseForm: explicit fields dict + mapping API is the supported dynamic path
==============================================================================
BaseForm keys: ['a', 'b']
after bf['c'] = StringField(): keys: ['a', 'b', 'c'] | bf['c'] type: StringField
  ASSERT PASS: BaseForm mapping addition binds the UnboundField immediately
bf.data: {'a': 'x', 'b': 2, 'c': 'y'}
  ASSERT PASS: BaseForm processes all dict/mapping fields
after del bf['b']: keys: ['a', 'c'] | bf.data: {'a': 'x', 'c': 'y'}
  ASSERT PASS: BaseForm mapping deletion removes the field from the container

==============================================================================
8. Admin role derivation: class-per-role factory vs shared-base mutation
==============================================================================
admin keys: ['username', 'role', 'totp'] | admin username data: admin-u
editor keys: ['username', 'role']
  ASSERT PASS: each role gets an isolated collected schema
after AdminForm.audit_log assignment:
  in-flight admin instance keys: ['username', 'role', 'totp']
  NEW admin instance keys: ['username', 'role', 'totp', 'audit_log']
  editor new instance keys: ['username', 'role']
  ASSERT PASS: class-level add affects only future instances of that role class
after mutating SharedRoleBase.tenant_id post-priming:
  fresh SharedRoleBase instance keys: ['username', 'tenant_id']
  AdminRole cached keys (unchanged): ['username', 'admin_only'] | before: ['username', 'admin_only']
  ViewerRole cached keys (unchanged): ['username', 'viewer_only'] | before: ['username', 'viewer_only']
  fresh AdminRole instance keys: ['username', 'admin_only']
  fresh ViewerRole instance keys: ['username', 'viewer_only']
  ASSERT PASS: mutating a base class is picked up by new BASE instances
  ASSERT PASS: subclass caches are not invalidated by base mutation
  ASSERT PASS: fresh subclass instances keep the stale pre-mutation schema

##############################################################################
ALL 48 ASSERTIONS PASSED
##############################################################################
```

---

## 附：报告结论的适用范围

- 本报告所有行为结论均基于上述 HEAD 的源码与实测；WTForms 不同大版本（如 2.x 的 `Form` 曾通过 `__getattr__` 代理 `_fields`、字段顺序机制不同）可能存在差异，迁移时应以目标版本源码与 `tests/test_form.py` 为准。
- 探针覆盖的是 WTForms 核心 `Form`/`BaseForm` 声明式字段机制；`FormField`/`FieldList` 嵌套表单内部各自是独立 `Form`/容器，其字段收集与缓存遵循同一套元类规则，但嵌套条目的构造与 `post_process` 传播另有 [`docs/forms.rst`](docs/forms.rst) 与 `wtforms/fields/form.py`、`wtforms/fields/list.py` 的专门逻辑。
- 本报告不修改 WTForms 源码；仓库工作区在报告生成后仅新增本文件 `wtforms-dynamic-field-inheritance.md`。
