// lru_cache, safe Rust, index arena: the nodes live in one Vec and link each other by index (no `unsafe`,
// no reference counting). The same key stream, capacity and output as py/lru_cache.py.
use std::collections::HashMap;
use std::env;

const CAPACITY: usize = 4096;
const KEYS: i64 = 16384;
const MOD: i64 = 2147483647;
const NIL: usize = usize::MAX;
const HEAD: usize = 0;
const TAIL: usize = 1;

struct Node {
    key: i64,
    value: i64,
    prev: usize,
    next: usize,
}

fn next_state(s: i64) -> i64 {
    (s * 48271) % MOD
}

fn unlink(nodes: &mut [Node], n: usize) {
    let (p, x) = (nodes[n].prev, nodes[n].next);
    if p != NIL {
        nodes[p].next = x;
    }
    if x != NIL {
        nodes[x].prev = p;
    }
    nodes[n].prev = NIL;
    nodes[n].next = NIL;
}

fn push_front(nodes: &mut [Node], n: usize) {
    let first = nodes[HEAD].next;
    nodes[n].prev = HEAD;
    nodes[n].next = first;
    nodes[HEAD].next = n;
    if first != NIL {
        nodes[first].prev = n;
    }
}

fn main() {
    let n: i64 = env::args().nth(1).expect("usage: lru_cache N").parse().expect("N is an integer");
    let mut table: HashMap<i64, usize> = HashMap::new();
    let mut nodes: Vec<Node> = Vec::with_capacity(CAPACITY + 2);
    nodes.push(Node { key: -1, value: 0, prev: NIL, next: TAIL });
    nodes.push(Node { key: -2, value: 0, prev: HEAD, next: NIL });
    let mut free: Vec<usize> = Vec::new();
    let mut s: i64 = 12345;
    let (mut hits, mut misses, mut evicted, mut total) = (0i64, 0i64, 0i64, 0i64);
    for i in 0..n {
        s = next_state(s);
        let a = s % KEYS;
        s = next_state(s);
        let b = s % KEYS;
        let key = a * b / KEYS;
        if let Some(&found) = table.get(&key) {
            hits += 1;
            total += nodes[found].value;
            nodes[found].value += i;
            unlink(&mut nodes, found);
            push_front(&mut nodes, found);
        } else {
            misses += 1;
            if table.len() >= CAPACITY {
                let last = nodes[TAIL].prev;
                if last != NIL {
                    unlink(&mut nodes, last);
                    table.remove(&nodes[last].key);
                    free.push(last);
                    evicted += 1;
                }
            }
            let fresh = Node { key, value: i, prev: NIL, next: NIL };
            let at = match free.pop() {
                Some(at) => {
                    nodes[at] = fresh;
                    at
                }
                None => {
                    nodes.push(fresh);
                    nodes.len() - 1
                }
            };
            table.insert(key, at);
            push_front(&mut nodes, at);
        }
    }
    println!("{} {} {} {} {}", hits, misses, evicted, table.len(), total);
}
