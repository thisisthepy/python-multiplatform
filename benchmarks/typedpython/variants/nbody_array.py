"""nbody with its seven arrays as `array.array("d")` in place of `list[float]` (#41).

The same program as py/nbody.py, statement for statement; only the container differs. On a free-threaded
build a function with three or more list parameters reads and stores element by element (design
typedpython.md 4.3.6: the public critical section API locks two objects at most, so the lists cannot be
copied in and written back as one step that some CPython interleaving explains). A buffer has no such
step: its elements are doubles in place. Both print the same two numbers.
"""
import array
import math
import sys

PI: float = 3.141592653589793
SOLAR_MASS: float = 4 * PI * PI
DAYS_PER_YEAR: float = 365.24


def make_x() -> array.array[float]:
    return array.array("d", [0.0, 4.84143144246472090e+00, 8.34336671824457987e+00, 1.28943695621391310e+01, 1.53796971148509165e+01])


def make_y() -> array.array[float]:
    return array.array("d", [0.0, -1.16032004402742839e+00, 4.12479856412430479e+00, -1.51111514016986312e+01, -2.59193146099879641e+01])


def make_z() -> array.array[float]:
    return array.array("d", [0.0, -1.03622044471123109e-01, -4.03523417114321381e-01, -2.23307578892655734e-01, 1.79258772950371181e-01])


def make_vx() -> array.array[float]:
    return array.array("d", [0.0, 1.66007664274403694e-03 * DAYS_PER_YEAR, -2.76742510726862411e-03 * DAYS_PER_YEAR,
            2.96460137564761618e-03 * DAYS_PER_YEAR, 2.68067772490389322e-03 * DAYS_PER_YEAR])


def make_vy() -> array.array[float]:
    return array.array("d", [0.0, 7.69901118419740425e-03 * DAYS_PER_YEAR, 4.99852801234917238e-03 * DAYS_PER_YEAR,
            2.37847173959480950e-03 * DAYS_PER_YEAR, 1.62824170038242295e-03 * DAYS_PER_YEAR])


def make_vz() -> array.array[float]:
    return array.array("d", [0.0, -6.90460016972063023e-05 * DAYS_PER_YEAR, 2.30417297573763929e-05 * DAYS_PER_YEAR,
            -2.96589568540237556e-05 * DAYS_PER_YEAR, -9.51592254519715870e-05 * DAYS_PER_YEAR])


def make_mass() -> array.array[float]:
    return array.array("d", [SOLAR_MASS, 9.54791938424326609e-04 * SOLAR_MASS, 2.85885980666130812e-04 * SOLAR_MASS,
            4.36624404335156298e-05 * SOLAR_MASS, 5.15138902046611451e-05 * SOLAR_MASS])


def offset_momentum(vx: array.array[float], vy: array.array[float], vz: array.array[float], mass: array.array[float]) -> None:
    px: float = 0.0
    py: float = 0.0
    pz: float = 0.0
    for i in range(5):
        px += vx[i] * mass[i]
        py += vy[i] * mass[i]
        pz += vz[i] * mass[i]
    vx[0] = -px / SOLAR_MASS
    vy[0] = -py / SOLAR_MASS
    vz[0] = -pz / SOLAR_MASS


def advance(dt: float, steps: int, x: array.array[float], y: array.array[float], z: array.array[float],
            vx: array.array[float], vy: array.array[float], vz: array.array[float], mass: array.array[float]) -> None:
    for _ in range(steps):
        for i in range(5):
            for j in range(i + 1, 5):
                dx: float = x[i] - x[j]
                dy: float = y[i] - y[j]
                dz: float = z[i] - z[j]
                d2: float = dx * dx + dy * dy + dz * dz
                mag: float = dt / (d2 * math.sqrt(d2))
                vx[i] -= dx * mass[j] * mag
                vy[i] -= dy * mass[j] * mag
                vz[i] -= dz * mass[j] * mag
                vx[j] += dx * mass[i] * mag
                vy[j] += dy * mass[i] * mag
                vz[j] += dz * mass[i] * mag
        for i in range(5):
            x[i] += dt * vx[i]
            y[i] += dt * vy[i]
            z[i] += dt * vz[i]


def energy(x: array.array[float], y: array.array[float], z: array.array[float],
           vx: array.array[float], vy: array.array[float], vz: array.array[float], mass: array.array[float]) -> float:
    e: float = 0.0
    for i in range(5):
        e += 0.5 * mass[i] * (vx[i] * vx[i] + vy[i] * vy[i] + vz[i] * vz[i])
        for j in range(i + 1, 5):
            dx: float = x[i] - x[j]
            dy: float = y[i] - y[j]
            dz: float = z[i] - z[j]
            e -= mass[i] * mass[j] / math.sqrt(dx * dx + dy * dy + dz * dz)
    return e


def main() -> None:
    n: int = int(sys.argv[1])
    x = make_x()
    y = make_y()
    z = make_z()
    vx = make_vx()
    vy = make_vy()
    vz = make_vz()
    mass = make_mass()
    offset_momentum(vx, vy, vz, mass)
    before: float = energy(x, y, z, vx, vy, vz, mass)
    advance(0.01, n, x, y, z, vx, vy, vz, mass)
    after: float = energy(x, y, z, vx, vy, vz, mass)
    print(f"{before:.9f} {after:.9f}")


if __name__ == "__main__":
    main()
