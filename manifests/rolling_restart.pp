# @summary Restarts mgrep, one node at a time, when its dictionary was updated
#
# @param redis_host
#   Redis holding the dictionary timestamp, which is only read
# @param redis_port
#   Port of that Redis
# @param lock_redis_host
#   Redis for the restart lock, the same one for all nodes
# @param lock_redis_port
#   Port of that Redis
# @param mgrep_port
#   Port mgrep listens on, here and on the peers
# @param peers
#   The other mgrep nodes. This node only restarts while all of them answer
#   queries, so they have to accept connections from it on mgrep_port. If empty,
#   only the lock keeps nodes from restarting at the same time.
# @param primary_node
#   No longer used: all nodes have the same role
# @param cron_string
#   How often to check
# @param verbose
#   Log every check to /var/log/mgreprestart
class mgrep::rolling_restart (
  Stdlib::Host $redis_host        = 'localhost',
  Stdlib::Port $redis_port        = 6379,
  Stdlib::Host $lock_redis_host   = $redis_host,
  Stdlib::Port $lock_redis_port   = $redis_port,
  Stdlib::Port $mgrep_port        = 55555,
  Array[Stdlib::Host] $peers      = [],
  Optional[Boolean] $primary_node = undef,
  String $cron_string             = '*/5 * * * *',
  Boolean $verbose                = true,
) {
  ensure_packages(['python3-redis'])

  file { '/opt/mgrep/bin/rolling-restart':
    mode   => '0755',
    owner  => root,
    group  => root,
    source => 'puppet:///modules/mgrep/rolling-restart',
  }

  if $verbose {
    $verbose_flag = '-v >> /var/log/mgreprestart 2>&1'
  } else {
    $verbose_flag = '> /dev/null 2>&1'
  }

  $peer_flags = $peers.map |$peer| { "-P ${peer} " }.join
  $redis_flags = "-r ${redis_host} -p ${redis_port} --lock-redis-host ${lock_redis_host} --lock-redis-port ${lock_redis_port}"
  $mgrep_flags = "--mgrep-port ${mgrep_port} ${peer_flags}"
  $cron_content = "${cron_string} root /opt/mgrep/bin/rolling-restart ${redis_flags} ${mgrep_flags}${verbose_flag}\n"

  file { '/etc/cron.d/mgrep-rolling-restart':
    mode    => '0644',
    content => $cron_content,
  }
}
