- The hardware reports page now lists one row per measured or failing backend
  (CPU, Metal, CUDA, HIP or SYCL) with its own exactness and result, filters
  rows by device text, backend, exactness, result and operating system in the
  browser when JavaScript is available, and keeps the newest report when the
  same device and backend repeat on the same machine, linking the older report
  from the newest row. A device's Exactness is its twin-measurement status, its
  Result fails when the device or its state rows fail, a Metal row also fails
  when the Metal gate or a Metal unit test fails, a failing backend without a
  recorded device still gets a failing row, and a second card of the same model
  in one report keeps its own row
  ([page tests](tools/rc1-tester/tests/test_hw_reports_gate.py)).
