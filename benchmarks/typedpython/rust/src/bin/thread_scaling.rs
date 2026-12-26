// Thread scaling (design 9): the same sum as py/thread_scaling.py, std::thread::scope over the same chunks, no unsafe.
fn work(lo: i64, hi: i64, n: i64) -> f64 {
    let mut t = 0.0;
    for i in lo..hi {
        for j in 0..n {
            t += 1.0 / (((i + j) * (i + j + 1) / 2 + i + 1) as f64);
        }
    }
    t
}

fn main() {
    let mut args = std::env::args().skip(1).map(|a| a.parse::<i64>().expect("an integer"));
    let n = args.next().expect("N");
    let count = args.next().expect("T");
    let total: f64 = std::thread::scope(|s| {
        let threads: Vec<_> = (0..count)
            .map(|k| s.spawn(move || work(n * k / count, n * (k + 1) / count, n)))
            .collect();
        threads.into_iter().map(|t| t.join().unwrap()).fold(0.0, |a, b| a + b)
    });
    println!("{total:.9}");
}
