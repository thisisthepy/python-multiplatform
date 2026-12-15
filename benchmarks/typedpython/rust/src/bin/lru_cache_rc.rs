// lru_cache, safe Rust, reference counted: each node is an Rc<RefCell<Node>>, `next` owns, `prev` is weak
// (no `unsafe`). The same key stream, capacity and output as py/lru_cache.py.
use std::cell::RefCell;
use std::collections::HashMap;
use std::env;
use std::rc::{Rc, Weak};

const CAPACITY: usize = 4096;
const KEYS: i64 = 16384;
const MOD: i64 = 2147483647;

type Link = Rc<RefCell<Node>>;

struct Node {
    key: i64,
    value: i64,
    prev: Option<Weak<RefCell<Node>>>,
    next: Option<Link>,
}

fn node(key: i64, value: i64) -> Link {
    Rc::new(RefCell::new(Node { key, value, prev: None, next: None }))
}

fn next_state(s: i64) -> i64 {
    (s * 48271) % MOD
}

fn unlink(n: &Link) {
    let p = n.borrow_mut().prev.take().and_then(|w| w.upgrade());
    let x = n.borrow_mut().next.take();
    if let Some(x) = &x {
        x.borrow_mut().prev = p.as_ref().map(Rc::downgrade);
    }
    if let Some(p) = &p {
        p.borrow_mut().next = x;
    }
}

fn push_front(head: &Link, n: &Link) {
    let first = head.borrow_mut().next.take();
    if let Some(first) = &first {
        first.borrow_mut().prev = Some(Rc::downgrade(n));
    }
    {
        let mut b = n.borrow_mut();
        b.prev = Some(Rc::downgrade(head));
        b.next = first;
    }
    head.borrow_mut().next = Some(Rc::clone(n));
}

fn main() {
    let n: i64 = env::args().nth(1).expect("usage: lru_cache_rc N").parse().expect("N is an integer");
    let mut table: HashMap<i64, Link> = HashMap::new();
    let head = node(-1, 0);
    let tail = node(-2, 0);
    head.borrow_mut().next = Some(Rc::clone(&tail));
    tail.borrow_mut().prev = Some(Rc::downgrade(&head));
    let mut s: i64 = 12345;
    let (mut hits, mut misses, mut evicted, mut total) = (0i64, 0i64, 0i64, 0i64);
    for i in 0..n {
        s = next_state(s);
        let a = s % KEYS;
        s = next_state(s);
        let b = s % KEYS;
        let key = a * b / KEYS;
        if let Some(found) = table.get(&key).cloned() {
            hits += 1;
            {
                let mut f = found.borrow_mut();
                total += f.value;
                f.value += i;
            }
            unlink(&found);
            push_front(&head, &found);
        } else {
            misses += 1;
            if table.len() >= CAPACITY {
                let last = tail.borrow().prev.as_ref().and_then(|w| w.upgrade());
                if let Some(last) = last {
                    unlink(&last);
                    table.remove(&last.borrow().key);
                    evicted += 1;
                }
            }
            let fresh = node(key, i);
            table.insert(key, Rc::clone(&fresh));
            push_front(&head, &fresh);
        }
    }
    println!("{} {} {} {} {}", hits, misses, evicted, table.len(), total);
    // the list is a chain of owning `next` links: drop it link by link, not recursively
    let mut cur = head.borrow_mut().next.take();
    while let Some(n) = cur {
        cur = n.borrow_mut().next.take();
    }
}
