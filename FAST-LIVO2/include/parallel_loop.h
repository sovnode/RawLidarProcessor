#ifndef PARALLEL_LOOP_H_
#define PARALLEL_LOOP_H_

// Threads for the many short loops of one scan.
//
// An OpenMP loop ends only when every thread has reported back. With loops of well under a millisecond, that wait took
// longer than the work, above all on a computer that is busy with other programs. Here the calling thread works too, and
// the loop ends as soon as every block is done: a helper that is asleep is not waited for.

#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <memory>
#include <mutex>
#include <thread>
#include <vector>

class ParallelLoop
{
  struct Job
  {
    std::atomic<int> next{0}, done{0};
    int size = 0, block = 1, blocks = 0;
    void (*run)(const void *, int, int) = nullptr;
    const void *body = nullptr;

    void work()
    {
      for (int b; (b = next.fetch_add(1, std::memory_order_relaxed)) < blocks;)
      {
        run(body, b * block, b + 1 < blocks ? (b + 1) * block : size);
        done.fetch_add(1, std::memory_order_release);
      }
    }
  };

  std::vector<std::thread> helpers_;
  std::mutex mutex_;
  std::condition_variable wake_;
  std::shared_ptr<Job> job_;
  std::atomic<uint64_t> number_{0};  // of the current job
  std::atomic<bool> quit_{false};

  void help()
  {
    for (uint64_t seen = 0;;)
    {
      // Look out for the next loop of the same scan for a moment: waking up takes longer than waiting.
      const auto until = std::chrono::steady_clock::now() + std::chrono::microseconds(300);
      while (number_.load(std::memory_order_relaxed) == seen && !quit_ && std::chrono::steady_clock::now() < until)
        std::this_thread::yield();
      std::shared_ptr<Job> job;
      {
        std::unique_lock<std::mutex> lock(mutex_);
        wake_.wait(lock, [&] { return quit_ || number_ != seen; });
        if (quit_) return;
        seen = number_;
        job = job_;
      }
      job->work();
    }
  }

  explicit ParallelLoop(int threads)
  {
    for (int i = 1; i < threads; ++i) helpers_.emplace_back([this] { help(); });
  }

  template <class Body> static void run_block(const void *body, int from, int to) noexcept
  {
    for (int i = from; i < to; ++i) (*static_cast<const Body *>(body))(i);
  }

public:
  ParallelLoop(const ParallelLoop &) = delete;
  ParallelLoop &operator=(const ParallelLoop &) = delete;

  ~ParallelLoop()
  {
    {
      std::lock_guard<std::mutex> lock(mutex_);
      quit_ = true;
    }
    wake_.notify_all();
    for (auto &helper : helpers_) helper.join();
  }

  static int &threads()  // set before the first loop
  {
    static int count = std::max(1, static_cast<int>(std::thread::hardware_concurrency()));
    return count;
  }

  static ParallelLoop &shared()
  {
    static ParallelLoop loop(threads());
    return loop;
  }

  // body(i) for every i in 0..size-1, `block` neighbours at a time. The calls must not depend on each other.
  template <class Body> void operator()(int size, int block, const Body &body)
  {
    const int blocks = (size + block - 1) / block;
    if (blocks <= 1 || helpers_.empty())
    {
      if (size > 0) run_block<Body>(&body, 0, size);
      return;
    }
    auto job = std::make_shared<Job>();
    job->size = size;
    job->block = block;
    job->blocks = blocks;
    job->run = &run_block<Body>;
    job->body = &body;
    {
      std::lock_guard<std::mutex> lock(mutex_);
      job_ = job;
      number_.fetch_add(1);
    }
    wake_.notify_all();
    job->work();
    while (job->done.load(std::memory_order_acquire) != blocks) std::this_thread::yield();
  }
};

template <class Body> inline void parallel_loop(int size, int block, const Body &body) { ParallelLoop::shared()(size, block, body); }

#endif
