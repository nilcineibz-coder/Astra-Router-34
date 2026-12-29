use super::*;

#[test]
fn guided_partial_page_preserves_unvisited_contacts_and_postpones_retries() {
    let jobs: Vec<Task> = (0..20)
        .map(|i| (Some(i), i, (1, 2), (1, 2), "contact"))
        .collect();
    let mut counts = Counts::new();
    let mut sweep = Sweep::default();
    let page = sweep.page(&mut counts, jobs.clone());
    assert_eq!(page.len(), 4);
    assert_eq!(sweep.visited38(&[3, 1, 3, 90]), 2);
    sweep.limit38 = Some(8);
    let page = sweep.page(&mut counts, jobs.clone());
    assert_eq!(counts["remaining"], 18);
    assert_eq!(page, [0, 2, 4, 5, 6, 7, 8, 9].map(|i| jobs[i]));
    assert_eq!(sweep.visited38(&(0..8).collect::<Vec<_>>()), 8);
    sweep.improved();
    sweep.limit38 = Some(16);
    let page = sweep.page(&mut counts, jobs.clone());
    assert_eq!(counts["untried"], 10);
    assert_eq!(page.len(), 16);
    assert_eq!(&page[..10], &jobs[10..]);
    assert_eq!(&page[10..12], &[jobs[3], jobs[1]]);
}

fn line(rows: &[(Id, Id, f64)]) -> Pads {
    rows.iter()
        .map(|&(id, net, x)| (id, (net, (x, 0.), vec![0])))
        .collect()
}

#[test]
fn keeps_real_roots_and_bridges_only_the_remaining_components() {
    let pads = line(&[(1, 9, 0.), (2, 9, 2.), (3, 9, 8.), (4, 9, 9.), (5, 9, 12.)]);
    let mut roots = vec![
        (1, 9, 1, 2),   // already connected
        (8, 9, 1, 3),   // real pending connection
        (9, 9, 3, 2),   // redundant after 8
        (10, 9, 4, 99), // stale terminal
    ];
    let mut parts = vec![vec![1, 2], vec![3], vec![4], vec![5]];
    for _ in 0..2 {
        let (counts, jobs) = plan(
            roots.clone(),
            vec![(9, parts.clone())],
            &pads,
            HashSet::new(),
            0.5,
            0,
            &mut || Ok(()),
        )
        .unwrap();
        assert_eq!(counts["missing_root"], 2);
        assert_eq!(counts["contact"], 1);
        assert_eq!(
            jobs,
            vec![
                (None, 9, (3, 4), (3, 4), "missing_root"),
                (Some(8), 9, (3, 1), (3, 2), "contact"),
                (None, 9, (4, 5), (4, 5), "missing_root"),
            ]
        );
        roots.reverse();
        parts.reverse();
        for part in &mut parts {
            part.reverse();
        }
    }
}

#[test]
fn electrically_complete_net_ignores_stale_pending_root() {
    let pads = line(&[(1, 3, 0.), (2, 3, 1.)]);
    let (counts, jobs) = plan(
        vec![(7, 3, 1, 2)],
        vec![(3, vec![vec![1, 2]])],
        &pads,
        HashSet::new(),
        0.5,
        0,
        &mut || Ok(()),
    )
    .unwrap();
    assert_eq!(counts["remaining"], 0);
    assert!(jobs.is_empty());
}

#[test]
fn preserves_witness_while_trading_layer_change_against_distance() {
    let mut pads = line(&[(1, 2, 0.), (2, 2, 1.), (3, 2, 1.2), (4, 2, 5.)]);
    pads.get_mut(&2).unwrap().2 = vec![1];
    for (pitch, target) in [(0.5, 3), (0.1, 2)] {
        let (_, jobs) = plan(
            vec![(7, 2, 1, 4)],
            vec![(2, vec![vec![1], vec![4, 3, 2]])],
            &pads,
            HashSet::new(),
            pitch,
            0,
            &mut || Ok(()),
        )
        .unwrap();
        assert_eq!(jobs, vec![(Some(7), 2, (1, 4), (1, target), "contact")]);
    }
}

#[test]
fn shared_contact_precedes_shorter_single_use_contact() {
    let pads = line(&[
        (1, 1, 0.),
        (2, 1, 1.),
        (3, 1, 5.),
        (4, 1, 6.),
        (5, 2, 0.),
        (6, 2, 1.),
        (7, 2, 2.),
    ]);
    let (_, jobs) = plan(
        vec![(1, 1, 1, 3), (2, 1, 2, 4), (3, 2, 6, 7)],
        vec![
            (1, vec![vec![1, 2], vec![3], vec![4]]),
            (2, vec![vec![5, 6], vec![7]]),
        ],
        &pads,
        HashSet::new(),
        0.5,
        0,
        &mut || Ok(()),
    )
    .unwrap();
    assert_eq!(
        jobs.iter().map(|j| j.0).collect::<Vec<_>>(),
        [Some(1), Some(2), Some(3)]
    );
}

#[test]
fn pagination_rotates_across_all_lanes_without_repeating_jobs() {
    let mut pads = Pads::new();
    let mut groups = vec![];
    let mut roots = vec![];
    for net in (1..=8).rev() {
        let a = 10 * net;
        let b = a + 1;
        pads.insert(a, (net, (0., 0.), vec![0]));
        pads.insert(b, (net, (net as f64, 0.), vec![0]));
        let mut dst = vec![b];
        if net == 2 || net == 6 {
            dst.push(b + 1);
            pads.insert(b + 1, (net, (20., 0.), vec![0]));
        }
        if !matches!(net, 1 | 5 | 7) {
            roots.push((net, net, a, b));
        }
        groups.push((net, vec![vec![a], dst]));
    }
    let page = |offset| {
        plan(
            roots.clone(),
            groups.clone(),
            &pads,
            HashSet::from([3, 7]),
            0.5,
            offset,
            &mut || Ok(()),
        )
        .unwrap()
    };
    let labels = ["missing_root", "contact", "plane", "isolated"];
    for offset in [0, 4] {
        let (counts, jobs) = page(offset);
        assert_eq!(counts["remaining"], 8 - offset);
        assert_eq!(jobs.len(), 4);
        for (i, &label) in labels.iter().enumerate() {
            assert_eq!(counts[label], 2);
            assert_eq!(jobs[i].4, label);
            assert_eq!(jobs[i].1, (offset + i + 1) as Id);
        }
    }
    let (counts, tail) = page(6);
    assert_eq!(counts["remaining"], 2);
    assert_eq!(tail.as_slice(), &page(4).1[2..]);
    assert_eq!(tail[0].0, None); // plane access with no surviving root
    let (counts, past_end) = page(20);
    assert_eq!(counts["remaining"], 0);
    assert!(past_end.is_empty());
}

#[test]
fn cancellation_stops_pair_scan_without_partial_plan() {
    let pads = line(&[(1, 1, 0.), (2, 1, 2.), (3, 1, 4.), (4, 1, 6.)]);
    let mut calls = 0;
    let result = plan(
        vec![],
        vec![(1, vec![vec![1, 2], vec![3, 4]])],
        &pads,
        HashSet::new(),
        0.5,
        0,
        &mut || {
            calls += 1;
            if calls == 3 {
                return Err(crate::invalid("cancelled"));
            }
            Ok(())
        },
    );
    assert!(result.is_err());
    assert_eq!(calls, 3);
}

#[test]
fn malformed_partitions_do_not_poison_valid_nets() {
    let pads = line(&[
        (1, 1, 0.),
        (2, 2, 1.),
        (3, 3, 2.),
        (4, 4, 3.),
        (5, 5, f64::NAN),
        (6, 5, 4.),
        (7, 6, 0.),
        (8, 6, 1.),
    ]);
    let groups = vec![
        (1, vec![vec![], vec![1]]),
        (2, vec![vec![2], vec![2]]),
        (3, vec![vec![3], vec![99]]),
        (4, vec![vec![4], vec![7]]),
        (5, vec![vec![5], vec![6]]),
        (6, vec![vec![7], vec![8]]),
    ];
    let (counts, jobs) = plan(
        vec![],
        groups,
        &pads,
        HashSet::new(),
        0.5,
        0,
        &mut || Ok(()),
    )
    .unwrap();
    assert_eq!(counts["invalid_partition"], 5);
    assert_eq!(jobs, vec![(None, 6, (7, 8), (7, 8), "missing_root")]);
}

#[test]
fn duplicate_partition_for_same_net_is_rejected() {
    let pads = line(&[(1, 1, 0.), (2, 1, 1.)]);
    let partition = (1, vec![vec![1], vec![2]]);
    let result = plan(
        vec![],
        vec![partition; 2],
        &pads,
        HashSet::new(),
        0.5,
        0,
        &mut || Ok(()),
    );
    assert!(result.is_err());
}
