"""只检查交付的源码。全局引用与临时运行时裁剪共用编译器的作用域判定。"""
import ast
import builtins
import symtable

from labmon import workerctl


_MODULE_NAMES = {"__name__", "__file__", "__builtins__", "__doc__", "__package__",
                 "__spec__", "__annotations__", "__loader__", "__cached__"}


def missing_globals(source, filename, namespace=None):
    table = symtable.symtable(source, filename, "exec")
    # 已执行的裁剪脚本按真实绑定核对。跨平台静态检查也认条件分支与 TYPE_CHECKING 中的导入。
    if namespace is None:
        namespace = workerctl._runtime_bindings([source])
    return set(workerctl._runtime_globals(table)).difference(namespace, vars(builtins), _MODULE_NAMES)


def check_source(source, filename, *, injected=()):
    """编译与符号检查分别拦截非法控制流和延迟到调用时才报错的漏裁剪。"""
    tree = ast.parse(source, filename=filename, feature_version=(3, 8))
    compile(tree, filename, "exec", dont_inherit=True)
    missing = missing_globals(source, filename).difference(injected)
    if missing:
        raise AssertionError(f"{filename} 引用了未定义全局名：{sorted(missing)}")
    return tree
