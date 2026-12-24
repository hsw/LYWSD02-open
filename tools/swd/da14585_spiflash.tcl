# DA14585 external SPI NOR flash access over SWD, by bit-banging the flash pins through the
# chip's GPIO registers while the CPU is halted. No code is loaded into the chip.
#
# Flash pins (LYWSD02, same as the SUOTA GPIO_MAP 0x05060300):
#   P0_0 CLK, P0_3 CS, P0_6 MOSI (chip -> flash), P0_5 MISO (flash -> chip)
#
# Commands (after `init`):
#   da_attach                 halt, freeze the watchdog, take the flash pins as GPIO
#   da_jedec                  -> "a1 28 13" expected
#   da_read ADDR N            hex dump of N bytes
#   da_clear ADDR VALUE       program ONE byte; only 1->0 bit clears, only inside the
#                             allowed window (default: the bank-1 image header 0x4000..0x403F);
#                             reads back and verifies
#   da_poweroff_note          reminder: power-cycle the clock to boot through the bootloader
#
# Writes are refused unless the current byte allows them as pure bit clears.

set P0_DATA   0x50003000
set P0_SET    0x50003002
set P0_RESET  0x50003004
set MODE_CLK  0x50003006
set MODE_CS   0x5000300C
set MODE_MISO 0x50003010
set MODE_MOSI 0x50003012
set B_CLK  0x01
set B_CS   0x08
set B_MISO 0x20
set B_MOSI 0x40
set CLEAR_LO 0x4000
set CLEAR_HI 0x4040

proc rd16 {addr} {
    return [lindex [read_memory $addr 16 1] 0]
}
proc wr16 {addr val} {
    write_memory $addr 16 [list $val]
}

proc da_attach {} {
    global P0_SET MODE_CLK MODE_CS MODE_MISO MODE_MOSI B_CS
    halt 1000
    # freeze the watchdog while we hold the CPU (SET_FREEZE_REG, FRZ_WDOG)
    wr16 0x50003300 0x0008
    # CS high first, then the pins become GPIO: outputs PUPD=3, MISO input pull-up
    wr16 $P0_SET $B_CS
    wr16 $MODE_CS   0x0300
    wr16 $MODE_CLK  0x0300
    wr16 $MODE_MOSI 0x0300
    wr16 $MODE_MISO 0x0100
    global P0_RESET B_CLK
    wr16 $P0_RESET $B_CLK
    echo "attached: CPU halted, watchdog frozen, flash pins on GPIO"
}

proc cs_lo {} { global P0_RESET B_CS; wr16 $P0_RESET $B_CS }
proc cs_hi {} { global P0_SET B_CS; wr16 $P0_SET $B_CS }

# SPI mode 0, MSB first
proc xfer {byte} {
    global P0_DATA P0_SET P0_RESET B_CLK B_MISO B_MOSI
    set in 0
    for {set i 7} {$i >= 0} {incr i -1} {
        if {($byte >> $i) & 1} { wr16 $P0_SET $B_MOSI } else { wr16 $P0_RESET $B_MOSI }
        wr16 $P0_SET $B_CLK
        set bit [expr {([rd16 $P0_DATA] & $B_MISO) ? 1 : 0}]
        wr16 $P0_RESET $B_CLK
        set in [expr {($in << 1) | $bit}]
    }
    return $in
}

proc cmd {bytes {nread 0}} {
    cs_lo
    foreach b $bytes { xfer $b }
    set out {}
    for {set i 0} {$i < $nread} {incr i} { lappend out [xfer 0xFF] }
    cs_hi
    return $out
}

proc hexl {l} { set s {}; foreach b $l { append s [format "%02x " $b] }; return [string trim $s] }

proc da_wake {} { cmd {0xAB}; sleep 1 }

proc da_jedec {} {
    da_wake
    set id [cmd {0x9F} 3]
    echo "JEDEC: [hexl $id]"
    return $id
}

proc status {} { return [lindex [cmd {0x05} 1] 0] }

proc da_read {addr n} {
    da_wake
    set a2 [expr {($addr >> 16) & 0xFF}]
    set a1 [expr {($addr >> 8) & 0xFF}]
    set a0 [expr {$addr & 0xFF}]
    set data [cmd [list 0x03 $a2 $a1 $a0] $n]
    for {set i 0} {$i < $n} {incr i 16} {
        echo [format "%06x: %s" [expr {$addr + $i}] [hexl [lrange $data $i [expr {$i + 15}]]]]
    }
    return $data
}

proc da_clear {addr val} {
    global CLEAR_LO CLEAR_HI
    if {$addr < $CLEAR_LO || $addr >= $CLEAR_HI} {
        error [format "refused: 0x%x outside the allowed window 0x%x..0x%x" $addr $CLEAR_LO $CLEAR_HI]
    }
    set cur [lindex [da_read $addr 1] 0]
    if {($val & ~$cur & 0xFF) != 0} {
        error [format "refused: 0x%02x -> 0x%02x would need a 0->1 bit (erase)" $cur $val]
    }
    if {$cur == $val} { echo "already 0x[format %02x $val], nothing to do"; return }
    cmd {0x06}
    set st [status]
    if {!($st & 0x02)} { error [format "write enable failed, status 0x%02x" $st] }
    set a2 [expr {($addr >> 16) & 0xFF}]
    set a1 [expr {($addr >> 8) & 0xFF}]
    set a0 [expr {$addr & 0xFF}]
    cmd [list 0x02 $a2 $a1 $a0 $val]
    for {set i 0} {$i < 100} {incr i} {
        set st [status]
        if {!($st & 0x01)} break
        sleep 2
    }
    if {$st & 0x01} { error "program did not finish (WIP still set)" }
    cmd {0x04}
    set now [lindex [da_read $addr 1] 0]
    if {$now != $val} { error [format "verify FAILED: 0x%02x" $now] }
    echo [format "0x%06x: 0x%02x -> 0x%02x OK" $addr $cur $val]
}

proc da_poweroff_note {} {
    echo "Done. Disconnect power (or pull the coin cells) for 5 s: only a cold boot runs the bootloader."
}
