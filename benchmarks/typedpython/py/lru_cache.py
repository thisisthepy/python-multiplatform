import sys

CAPACITY: int = 4096
KEYS: int = 16384
MOD: int = 2147483647


class Node:
    __slots__ = ("key", "value", "prev", "next")
    key: int
    value: int
    prev: "Node | None"
    next: "Node | None"

    def __init__(self, key: int, value: int) -> None:
        self.key = key
        self.value = value
        self.prev = None
        self.next = None


def next_state(s: int) -> int:
    return (s * 48271) % MOD


def unlink(node: Node) -> None:
    p: Node | None = node.prev
    n: Node | None = node.next
    if p is not None:
        p.next = n
    if n is not None:
        n.prev = p
    node.prev = None
    node.next = None


def push_front(head: Node, node: Node) -> None:
    first: Node | None = head.next
    node.prev = head
    node.next = first
    head.next = node
    if first is not None:
        first.prev = node


def main() -> None:
    n: int = int(sys.argv[1])
    table: dict[int, Node] = {}
    head: Node = Node(-1, 0)
    tail: Node = Node(-2, 0)
    head.next = tail
    tail.prev = head
    s: int = 12345
    hits: int = 0
    misses: int = 0
    evicted: int = 0
    total: int = 0
    for i in range(n):
        s = next_state(s)
        a: int = s % KEYS
        s = next_state(s)
        b: int = s % KEYS
        key: int = a * b // KEYS
        found: Node | None = table.get(key)
        if found is not None:
            hits += 1
            total += found.value
            found.value = found.value + i
            unlink(found)
            push_front(head, found)
        else:
            misses += 1
            if len(table) >= CAPACITY:
                last: Node | None = tail.prev
                if last is not None:
                    unlink(last)
                    del table[last.key]
                    evicted += 1
            fresh: Node = Node(key, i)
            table[key] = fresh
            push_front(head, fresh)
    print(f"{hits} {misses} {evicted} {len(table)} {total}")


if __name__ == "__main__":
    main()
