# 动态依赖构建配方的编译与可信复用

合成构建操作只能观察同一目录中的素材或命名制品，输出为 UTF-8 数据。演练事件提供虚拟本地文件变更和构建重叠。 虚拟文件变更在所列时刻生效，收集源文件的先后只在配方顺序参与产物时有意义。

## 资料入口

`inputs` 保存独立的合成源文件与场景。文本使用 UTF-8，清单与文件内容绑定。JSON 文件给出本地目标能力、模拟事件、配置或请求。带标识的多条场景可分别读取。

本地使用 Python 3.11 与标准库。下面的命令清点资料完整性，并检查命令行入口及变更检测。

```sh
python3 inventory.py inputs
python3 -m unittest discover -s tests -v
```

## 构建配方语言 rbl

`rbl` 包把构建步骤实现为一门本地配方语言，只执行配方中声明、且位于合成操作
白名单（`parse`/`select`/`collect`/`read`/`exists`/`list_dir`）内的步骤，不提供
shell 或外部进程入口。

配方（`.buildspec`）按作用域声明命名制品、文件观察、`when exists(...)` 选择条件
与 `publish` 目标，每个声明保留物理行号，诊断与来源记录都能指回配方行。

核心保证：

* **事实链缓存**：步骤缓存键由配方哈希、操作版本、上游制品摘要、实际观察事实
  （含文件内容与“不存在”的负观察）和站点配置组成，而不是最外层输入名单。
* **动态依赖闭合**：`select` 选出的文件在选材步骤即读取并登记事实；`collect`
  在发布前闭合命名引用与裸路径，运行时依赖环在这一步才暴露并报出配方行。
* **边界与三段式处置**：构建中途内容变化可在重试预算内重做；存在性事实翻转
  （负观察失效）直接拒绝发布，失败配置不会替换完整旧制品；未进入观察链的
  无关变化归类为“忽略变化”，不引发重建。
* **作用域与并发隔离**：同名制品按作用域寻址，内容寻址 blob 不可变，引用与
  索引写入受锁保护，并发构建不会拼入另一配置的中间索引。
* **来源追溯**：发布包带 sidecar，记录当次实际读取、负观察、动态依赖、采用的
  步骤版本与配方行。

命令行入口（建议以隔离模式运行，避免当前目录被植入模块）：

```sh
# 按虚拟时间线演练一份配方，对照缓存命中、边界失效与忽略变化
python3 -E -s -m rbl scenario inputs/recipes/package.buildspec inputs/virtual-files.json --out build/publish
# 静态校验，并在提供素材目录时试跑以暴露运行时依赖环（环返回退出码 3）
python3 -E -s -m rbl check inputs/recipes/runtime-cycle.buildspec --probe-dir inputs --site north
# 在真实素材目录上构建，第二次等同构建应全部缓存命中
python3 -E -s -m rbl build inputs/recipes/package.buildspec <素材目录> <缓存目录> --site north --out build/publish
# 从已发布资料包追到实际读取、负观察与步骤版本
python3 -E -s -m rbl trace inputs/recipes/package.buildspec <缓存目录> --scope station --artifact package
```

`virtual-files.json` 的事件协议：`start`/`index`/`read_absent`/`file_baseline`/
`finish` 以运行 id 关联，`write` 按虚拟时刻注入文件变更；同一时刻不同运行可以
选择不同目标站点与供应名单。

