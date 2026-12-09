def increment(value):
    return value + 1


def double(value):
    return value * 2


class Base:
    def apply(self, value):
        return increment(value)
