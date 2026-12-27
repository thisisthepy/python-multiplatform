"""Thread scaling of an AOT program (design 9): the rows of a spectral-norm sum, split over threads. `thread_scaling.py N T`."""
import sys
import threading


class Part:
    lo: int
    hi: int
    n: int
    total: float

    def __init__(self, lo: int, hi: int, n: int) -> None:
        self.lo = lo
        self.hi = hi
        self.n = n
        self.total = 0.0


def work(p: Part) -> None:
    t = 0.0
    n = p.n
    for i in range(p.lo, p.hi):
        for j in range(n):
            t += 1.0 / float((i + j) * (i + j + 1) // 2 + i + 1)
    p.total = t


def main() -> None:
    n = int(sys.argv[1])
    count = int(sys.argv[2])
    parts: list[Part] = []
    threads: list[threading.Thread] = []
    for k in range(count):
        p = Part(n * k // count, n * (k + 1) // count, n)
        parts.append(p)
        threads.append(threading.Thread(target=work, args=(p,)))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    total = 0.0
    for p in parts:
        total += p.total
    print(f"{total:.9f}")


if __name__ == "__main__":
    main()
