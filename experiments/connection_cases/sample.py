from library import Base, double, increment as step


def direct(value):
    return step(value)


def overwritten(value):
    cb = step
    cb = double
    return cb(value)


def alternatives(flag, value):
    if flag:
        cb = step
    else:
        cb = double
    return cb(value)


def factory():
    return step


def indirect(value):
    return factory()(value)


def dispatch(fn, value):
    return fn(value)


def entry(value):
    return dispatch(double, value)


def transitive(value):
    return direct(value)


def stored_only():
    cb = step
    return cb


class Derived(Base):
    pass


def inherited(value):
    item = Derived()
    return item.apply(value)


def dynamic(obj, name, value):
    return getattr(obj, name)(value)
